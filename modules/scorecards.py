import datetime
import json
import os
import re
import time
import pandas as pd
import requests
from difflib import SequenceMatcher
from engine import (
    MASTER_DRIVERS_PATH,
    SCORECARDS_PATH,
    get_local_now,
    load_dataframe_auto,
    load_local_attendance_log,
    load_local_drivers,
    load_local_incidents_log,
    load_local_rescues_log,
    safe_save_dataframe,
)


def normalize_name(name_str):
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


def find_best_driver_match(target_key, available_keys, threshold=0.82):
    if not target_key or not available_keys:
        return None

    target_clean = str(target_key).strip().lower()
    target_norm = normalize_name(target_key)

    for key in available_keys:
        if target_clean == str(key).strip().lower():
            return key

    for key in available_keys:
        if target_norm and target_norm == normalize_name(key):
            return key

    best_match = None
    best_score = 0.0

    for key in available_keys:
        score = SequenceMatcher(None, target_clean, str(key).strip().lower()).ratio()
        if score > best_score and score >= threshold:
            best_score = score
            best_match = key

    return best_match


def _filter_penalized_rescues(matched_rescues_df):
    if matched_rescues_df is None or matched_rescues_df.empty:
        return pd.DataFrame()
    if "Penalize Rescued" in matched_rescues_df.columns:
        return matched_rescues_df[
            matched_rescues_df["Penalize Rescued"].fillna(False).astype(bool)
        ]
    return matched_rescues_df[
        matched_rescues_df["Reason"]
        .astype(str)
        .str.lower()
        .str.contains("behind on route|behind|slow", na=False)
    ]


def _amazon_week_to_month_info(week_str):
    raw = str(week_str).strip()
    m = re.search(r"(\d{4})[-_\s]*W?(\d{1,2})", raw, flags=re.IGNORECASE)
    if m:
        yr = int(m.group(1))
        wk = int(m.group(2))
    else:
        m_wk = re.search(r"W(\d{1,2})", raw, flags=re.IGNORECASE)
        if not m_wk:
            return None, None, None, None
        yr = get_local_now().year
        wk = int(m_wk.group(1))

    jan1 = datetime.date(yr, 1, 1)
    first_sun = jan1 + datetime.timedelta(days=(6 - jan1.weekday()) % 7)
    base_week = 1 if jan1.weekday() == 6 else 2

    week_start = first_sun + datetime.timedelta(weeks=(wk - base_week))
    week_end = week_start + datetime.timedelta(days=6)
    wednesday = week_start + datetime.timedelta(days=3)

    return (
        wednesday.strftime("%Y-%m"),
        wednesday.strftime("%B %Y"),
        week_start,
        week_end,
    )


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

    # Row-level deduplication (prevents double-weighting if a day file is uploaded twice)
    dedup_cols = [c for c in ["_Itin_Date", "Transporter Id", "Route code"] if c in raw.columns]
    if dedup_cols:
        before_cnt = len(raw)
        raw = raw.drop_duplicates(subset=dedup_cols, keep="last").reset_index(drop=True)
        report["duplicate_rows_dropped"] = before_cnt - len(raw)

    # Filter out incomplete/mid-day rows if Progress Status exists (keep COMPLETE)
    if "Progress Status" in raw.columns:
        status_upper = raw["Progress Status"].astype(str).str.strip().str.upper()
        if (status_upper == "COMPLETE").any():
            raw = raw[status_upper == "COMPLETE"].copy()

    # Filter out sweeper/rescuer rows (blank Planned outbound stem or '|' in Route code)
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


def get_available_scorecard_months(master_scorecards_df):
    if (
        master_scorecards_df is None
        or master_scorecards_df.empty
        or "Week" not in master_scorecards_df.columns
    ):
        return []

    month_map = {}
    for wk in master_scorecards_df["Week"].dropna().unique():
        m_key, m_lbl, _, _ = _amazon_week_to_month_info(wk)
        if m_key and m_lbl:
            month_map[m_key] = m_lbl

    return sorted(month_map.items(), key=lambda x: x[0], reverse=True)


def get_monthly_leaderboard(
    master_scorecards_df,
    month_key,
    min_monthly_deliveries=600,
    active_drivers_only=True,
    drivers_df=None,
):
    cols_order = [
        "Monthly Rank",
        "Driver Name",
        "Weeks in Month",
        "Monthly Avg DQI",
        "Best Week DQI",
        "Avg FICO",
        "Monthly Packages",
        "Rescues Performed",
        "Times Rescued",
        "DOTM Eligibility",
        "Weeks Included",
    ]

    if (
        master_scorecards_df is None
        or master_scorecards_df.empty
        or "Week" not in master_scorecards_df.columns
    ):
        return pd.DataFrame(columns=cols_order), []

    df = master_scorecards_df.copy()

    matched_weeks = []
    week_ranges = []
    for wk in df["Week"].dropna().unique():
        m_k, _, w_start, w_end = _amazon_week_to_month_info(wk)
        if m_k == month_key:
            matched_weeks.append(wk)
            if w_start and w_end:
                week_ranges.append((w_start, w_end))

    matched_weeks = sorted(matched_weeks)
    if not matched_weeks:
        return pd.DataFrame(columns=cols_order), []

    df = df[df["Week"].isin(matched_weeks)].copy()

    if active_drivers_only and drivers_df is not None and not drivers_df.empty:
        if "Status" in drivers_df.columns and "Driver Name" in drivers_df.columns:
            inactive_names = set(
                drivers_df[drivers_df["Status"].astype(str).str.upper() == "INACTIVE"][
                    "Driver Name"
                ]
                .astype(str)
                .str.strip()
                .unique()
            )
            df = df[~df["Driver Name"].astype(str).str.strip().isin(inactive_names)].copy()

    if df.empty:
        return pd.DataFrame(columns=cols_order), matched_weeks

    score_col = (
        "Unified_Composite_Score"
        if "Unified_Composite_Score" in df.columns
        else "Overall Score"
    )
    df[score_col] = pd.to_numeric(
        df[score_col].astype(str).str.replace("%", ""), errors="coerce"
    ).fillna(0.0)
    df["Packages Delivered"] = pd.to_numeric(
        df.get("Packages Delivered", 0), errors="coerce"
    ).fillna(0)
    df["FICO"] = pd.to_numeric(df.get("FICO", 0), errors="coerce").fillna(0.0)
    df["weighted_score_prod"] = df[score_col] * df["Packages Delivered"]

    month_start = min(r[0] for r in week_ranges) if week_ranges else None
    month_end = max(r[1] for r in week_ranges) if week_ranges else None

    incidents_df = load_local_incidents_log()
    rescues_df = load_local_rescues_log()

    records = []
    for d_name, group in df.groupby("Driver Name"):
        weeks_cnt = group["Week"].nunique()
        tot_pkgs = int(group["Packages Delivered"].sum())
        monthly_avg = (
            (group["weighted_score_prod"].sum() / tot_pkgs)
            if tot_pkgs > 0
            else group[score_col].mean()
        )
        best_wk = group[score_col].max()

        valid_fico = group[group["FICO"] > 0]["FICO"]
        avg_fico = round(valid_fico.mean(), 1) if not valid_fico.empty else 0.0

        rescued_cnt = (
            int(group["Times Rescued"].sum()) if "Times Rescued" in group.columns else 0
        )
        performed_cnt = (
            int(group["Rescues Performed"].sum())
            if "Rescues Performed" in group.columns
            else 0
        )

        if rescues_df is not None and not rescues_df.empty and month_start and month_end:
            r_dates = pd.to_datetime(rescues_df.get("Date"), errors="coerce").dt.date
            month_rescues = rescues_df[
                (r_dates >= month_start) & (r_dates <= month_end)
            ]
            if not month_rescues.empty:
                if "Rescued Driver" in month_rescues.columns:
                    r_match = month_rescues[
                        month_rescues["Rescued Driver"].apply(
                            lambda x: find_best_driver_match(x, [d_name]) == d_name
                        )
                    ]
                    rescued_cnt = len(_filter_penalized_rescues(r_match))
                if "Rescuer Driver" in month_rescues.columns:
                    p_match = month_rescues[
                        month_rescues["Rescuer Driver"].apply(
                            lambda x: find_best_driver_match(x, [d_name]) == d_name
                        )
                    ]
                    if "Rescuer Type" in p_match.columns:
                        p_match = p_match[
                            ~p_match["Rescuer Type"]
                            .astype(str)
                            .str.lower()
                            .str.contains("sweeper", na=False)
                        ]
                    performed_cnt = len(p_match)

        elig_status = "✅ Eligible"
        if (
            incidents_df is not None
            and not incidents_df.empty
            and "Driver Name" in incidents_df.columns
        ):
            matched_inc = find_best_driver_match(
                d_name, list(incidents_df["Driver Name"].dropna().unique())
            )
            if matched_inc:
                d_incs = incidents_df[incidents_df["Driver Name"] == matched_inc].copy()
                for _, inc in d_incs.iterrows():
                    sev = str(inc.get("Severity", "")).upper()
                    inc_dt = pd.to_datetime(inc.get("Date"), errors="coerce")
                    inc_d = inc_dt.date() if pd.notna(inc_dt) else None

                    if "CRITICAL" in sev:
                        elig_status = "🚫 Disqualified (Critical Incident)"
                        break
                    if inc_d and month_start and month_end:
                        if "SEVERE" in sev and (
                            (month_start - datetime.timedelta(days=30))
                            <= inc_d
                            <= month_end
                        ):
                            elig_status = "⛔ Ineligible (Severe Incident)"
                        elif (month_start <= inc_d <= month_end) and (
                            "MODERATE" in sev or "MINOR" in sev
                        ):
                            if elig_status == "✅ Eligible":
                                elig_status = "⚠️ Ineligible (Incident in Month)"

        if (
            elig_status == "✅ Eligible"
            and "Recognition_Eligible" in group.columns
            and not group["Recognition_Eligible"].fillna(True).astype(bool).all()
        ):
            elig_status = "⚠️ Recognition Hold"

        weeks_list_str = ", ".join(sorted(group["Week"].astype(str).unique()))

        records.append(
            {
                "Driver Name": d_name,
                "Weeks in Month": weeks_cnt,
                "Monthly Avg DQI": round(monthly_avg, 2),
                "Best Week DQI": round(best_wk, 2),
                "Avg FICO": avg_fico,
                "Monthly Packages": tot_pkgs,
                "Rescues Performed": performed_cnt,
                "Times Rescued": rescued_cnt,
                "DOTM Eligibility": elig_status,
                "Weeks Included": weeks_list_str,
            }
        )

    lb = pd.DataFrame(records)
    if lb.empty:
        return pd.DataFrame(columns=cols_order), matched_weeks

    qual_df = lb[lb["Monthly Packages"] >= min_monthly_deliveries].copy()
    unqual_df = lb[lb["Monthly Packages"] < min_monthly_deliveries].copy()

    qual_df = qual_df.sort_values(
        by=["Monthly Avg DQI", "Avg FICO", "Monthly Packages"],
        ascending=[False, False, False],
    ).reset_index(drop=True)
    qual_df["Monthly Rank"] = (qual_df.index + 1).astype(str)

    unqual_df = unqual_df.sort_values(
        by=["Monthly Packages", "Monthly Avg DQI"],
        ascending=[False, False],
    ).reset_index(drop=True)
    unqual_df["Monthly Rank"] = f"Unranked (< {min_monthly_deliveries} Pkgs)"

    final_lb = pd.concat([qual_df, unqual_df], ignore_index=True)
    return final_lb[cols_order], matched_weeks


def get_driver_historical_trend(master_scorecards_df, driver_name):
    if master_scorecards_df is None or master_scorecards_df.empty or "Driver Name" not in master_scorecards_df.columns:
        return pd.DataFrame(), {}, pd.DataFrame()

    df = master_scorecards_df.copy()
    all_drivers = list(df["Driver Name"].dropna().unique())
    matched_name = find_best_driver_match(driver_name, all_drivers, threshold=0.82)

    if not matched_name:
        return pd.DataFrame(), {}, pd.DataFrame()

    driver_df = df[df["Driver Name"] == matched_name].copy()
    score_col = "Unified_Composite_Score" if "Unified_Composite_Score" in driver_df.columns else "Overall Score"

    driver_df[score_col] = pd.to_numeric(
        driver_df[score_col].astype(str).str.replace("%", ""), errors="coerce"
    ).fillna(0.0)

    if "Week" in driver_df.columns:
        driver_df = driver_df.sort_values(by="Week", ascending=True).reset_index(drop=True)

    tot_pkgs = (
        pd.to_numeric(driver_df["Packages Delivered"], errors="coerce").sum()
        if "Packages Delivered" in driver_df.columns
        else 0
    )
    avg_dqi = driver_df[score_col].mean() if not driver_df.empty else 0.0
    max_dqi = driver_df[score_col].max() if not driver_df.empty else 0.0
    min_dqi = driver_df[score_col].min() if not driver_df.empty else 0.0

    recent_score = driver_df[score_col].iloc[-1] if not driver_df.empty else 0.0
    prev_score = driver_df[score_col].iloc[-2] if len(driver_df) > 1 else recent_score
    trend_delta = round(recent_score - prev_score, 2)

    incidents_df = load_local_incidents_log()
    driver_incidents_df = pd.DataFrame()
    incident_count = 0
    if incidents_df is not None and not incidents_df.empty and "Driver Name" in incidents_df.columns:
        inc_match_keys = list(incidents_df["Driver Name"].dropna().unique())
        matched_inc_name = find_best_driver_match(matched_name, inc_match_keys, threshold=0.82)
        if matched_inc_name:
            driver_incidents_df = (
                incidents_df[incidents_df["Driver Name"] == matched_inc_name]
                .sort_values(by="Date", ascending=False)
                .reset_index(drop=True)
            )
            incident_count = len(driver_incidents_df)

    summary = {
        "matched_name": matched_name,
        "weeks_tracked": len(driver_df),
        "avg_dqi": round(avg_dqi, 2),
        "max_dqi": round(max_dqi, 2),
        "min_dqi": round(min_dqi, 2),
        "recent_score": round(recent_score, 2),
        "trend_delta": trend_delta,
        "lifetime_packages": int(tot_pkgs) if pd.notna(tot_pkgs) else 0,
        "incident_count": incident_count,
    }

    return driver_df, summary, driver_incidents_df


def calculate_unified_scorecard(
    overview_file,
    cdf_file=None,
    concessions_file=None,
    rts_file=None,
    dvic_file=None,
    itinerary_files=None,
    return_itinerary_report: bool = False,
):
    if not overview_file:
        raise ValueError("Primary Overview Scorecard file is mandatory.")

    def load_df(file_item):
        if file_item is None:
            return None
        if isinstance(file_item, str):
            return pd.read_csv(file_item) if file_item.endswith(".csv") else pd.read_excel(file_item)
        else:
            try:
                return pd.read_csv(file_item)
            except Exception:
                file_item.seek(0)
                return pd.read_excel(file_item)

    overview_df = load_df(overview_file)
    overview_df.columns = [str(c).strip() for c in overview_df.columns]

    week_col = next((c for c in overview_df.columns if "week" in c.lower()), overview_df.columns[0])
    da_col = next(
        (c for c in overview_df.columns if "associate" in c.lower() or "driver" in c.lower() or "name" in c.lower()),
        overview_df.columns[1],
    )
    transporter_col = next((c for c in overview_df.columns if "transporter" in c.lower()), None)
    score_col = next((c for c in overview_df.columns if "overall score" in c.lower()), None)
    standing_col = next(
        (c for c in overview_df.columns if "overall standing" in c.lower() or "standing" in c.lower()),
        None,
    )
    fico_col = next(
        (c for c in overview_df.columns if "fico metric" in c.lower() or "fico score" in c.lower()),
        None,
    )
    pkg_col = next((c for c in overview_df.columns if "packages" in c.lower()), None)
    pod_col = next(
        (
            c
            for c in overview_df.columns
            if "pod" in c.lower()
            and "tier" not in c.lower()
            and "score" not in c.lower()
            and "weight" not in c.lower()
        ),
        None,
    )

    summary = pd.DataFrame()
    summary["Week"] = overview_df[week_col].astype(str).str.strip()
    summary["Driver Name"] = (
        overview_df[da_col].astype(str).str.strip().str.replace(r"\s+", " ", regex=True)
    )
    if transporter_col:
        summary["Transporter ID"] = overview_df[transporter_col].astype(str).str.strip()

    summary["Overall Score"] = (
        pd.to_numeric(overview_df[score_col].astype(str).str.replace("%", ""), errors="coerce")
        .fillna(0.0)
        .astype(float)
        if score_col
        else 0.0
    )
    summary["Overall Standing"] = overview_df[standing_col].astype(str).str.strip() if standing_col else "N/A"
    summary["FICO"] = pd.to_numeric(overview_df[fico_col], errors="coerce").fillna(0.0).astype(float) if fico_col else 0.0
    summary["Packages Delivered"] = (
        pd.to_numeric(overview_df[pkg_col], errors="coerce").fillna(0).astype(int) if pkg_col else 0
    )
    if pod_col:
        summary["POD %"] = overview_df[pod_col].astype(str).str.strip()

    def clean_key(val):
        if pd.isna(val):
            return ""
        return re.sub(r"\s+", " ", str(val)).strip().lower()

    summary["match_key"] = summary["Driver Name"].apply(clean_key)
    summary["cdf_penalty"] = 0.0
    summary["conc_penalty"] = 0.0
    summary["rts_penalty"] = 0.0
    summary["dvic_penalty"] = 0.0
    summary["incident_penalty"] = 0.0
    summary["rescue_received_penalty"] = 0.0
    summary["rescue_performed_bonus"] = 0.0
    summary["CDF_Count"] = 0
    summary["Concessions_Count"] = 0
    summary["RTS_Count"] = 0
    summary["DVIC_Count"] = 0
    summary["Times Rescued"] = 0
    summary["Rescues Performed"] = 0

    primary_keys = set(summary["match_key"].unique())

    cdf_df = load_df(cdf_file)
    if cdf_df is not None and not cdf_df.empty:
        cdf_df.columns = [str(c).strip() for c in cdf_df.columns]
        c_name_col = next(
            (c for c in cdf_df.columns if "associate" in c.lower() or "driver" in c.lower() or "name" in c.lower()),
            cdf_df.columns[0],
        )
        c_impact_col = next((c for c in cdf_df.columns if "impact" in c.lower()), None)
        cdf_df["raw_key"] = cdf_df[c_name_col].apply(clean_key)

        for raw_k, group in cdf_df.groupby("raw_key"):
            matched_key = find_best_driver_match(raw_k, primary_keys)
            if matched_key:
                p = sum(
                    5.0 if (c_impact_col and str(r[c_impact_col]).strip().upper() == "YES") else 3.0
                    for _, r in group.iterrows()
                )
                summary.loc[summary["match_key"] == matched_key, "cdf_penalty"] += float(p)
                summary.loc[summary["match_key"] == matched_key, "CDF_Count"] += int(len(group))

    conc_df = load_df(concessions_file)
    if conc_df is not None and not conc_df.empty:
        conc_df.columns = [str(c).strip() for c in conc_df.columns]
        cn_name_col = next(
            (c for c in conc_df.columns if "associate" in c.lower() or "driver" in c.lower() or "name" in c.lower()),
            conc_df.columns[0],
        )
        cn_impact_col = next((c for c in conc_df.columns if "impact" in c.lower()), None)
        conc_df["raw_key"] = conc_df[cn_name_col].apply(clean_key)

        for raw_k, group in conc_df.groupby("raw_key"):
            matched_key = find_best_driver_match(raw_k, primary_keys)
            if matched_key:
                p = sum(
                    6.0 if (cn_impact_col and str(r[cn_impact_col]).strip().upper() == "YES") else 4.0
                    for _, r in group.iterrows()
                )
                summary.loc[summary["match_key"] == matched_key, "conc_penalty"] += float(p)
                summary.loc[summary["match_key"] == matched_key, "Concessions_Count"] += int(len(group))

    rts_df = load_df(rts_file)
    if rts_df is not None and not rts_df.empty:
        rts_df.columns = [str(c).strip() for c in rts_df.columns]
        r_name_col = next(
            (c for c in rts_df.columns if "associate" in c.lower() or "driver" in c.lower() or "name" in c.lower()),
            rts_df.columns[0],
        )
        r_code_col = next((c for c in rts_df.columns if "code" in c.lower()), None)
        r_info_col = next(
            (
                c
                for c in rts_df.columns
                if "information" in c.lower() or "additional" in c.lower() or "contact" in c.lower()
            ),
            None,
        )

        def get_rts_pts(row):
            code = str(row[r_code_col]).strip() if r_code_col and r_code_col in row else ""
            info = (
                str(row[r_info_col]).strip()
                if r_info_col and r_info_col in row and pd.notna(row[r_info_col])
                else ""
            )
            if code == "NO RTS CODE SELECTED":
                return 3.0
            if not info or info.lower() in ["nan", "none", ""]:
                return 0.0
            elif "no after-hours contact" in info.lower():
                return 1.0
            elif any(
                term in info.lower()
                for term in ["no contact attempted", "no compliant contact", "text initiated"]
            ):
                return 2.0
            return 0.0

        rts_df["pts"] = rts_df.apply(get_rts_pts, axis=1)
        rts_df["raw_key"] = rts_df[r_name_col].apply(clean_key)

        for raw_k, group in rts_df.groupby("raw_key"):
            matched_key = find_best_driver_match(raw_k, primary_keys)
            if matched_key:
                summary.loc[summary["match_key"] == matched_key, "rts_penalty"] += float(group["pts"].sum())
                summary.loc[summary["match_key"] == matched_key, "RTS_Count"] += int((group["pts"] > 0).sum())

    dvic_df = load_df(dvic_file)
    if dvic_df is not None and not dvic_df.empty:
        dvic_df.columns = [str(c).strip() for c in dvic_df.columns]
        d_name_col = next(
            (
                c
                for c in dvic_df.columns
                if "transporter_name" in c.lower() or "driver" in c.lower() or "name" in c.lower()
            ),
            dvic_df.columns[0],
        )
        d_dur_col = next((c for c in dvic_df.columns if "duration" in c.lower() or "time" in c.lower()), None)

        if d_dur_col:
            dvic_df["raw_key"] = dvic_df[d_name_col].apply(clean_key)
            dvic_df["is_rushed"] = pd.to_numeric(dvic_df[d_dur_col], errors="coerce").fillna(999) < 90

            for raw_k, group in dvic_df.groupby("raw_key"):
                matched_key = find_best_driver_match(raw_k, primary_keys)
                if matched_key:
                    rushed_count = int(group["is_rushed"].sum())
                    summary.loc[summary["match_key"] == matched_key, "dvic_penalty"] += float(rushed_count * 5.0)
                    summary.loc[summary["match_key"] == matched_key, "DVIC_Count"] += rushed_count

    # Optional Cortex Daily Itineraries (Pace, Outbound Stem, Return Stem, Overtime)
    pace_cols = [
        "Itin_Routes_Count",
        "Avg_SPH",
        "Avg_Overtime_Min",
        "Avg_Dep_Diff_Min",
        "Avg_Outbound_Stem_Diff_Min",
        "Avg_Return_Stem_Min",
        "Avg_Break_Min",
    ]
    for pc in pace_cols:
        summary[pc] = float("nan")

    expected_week_str = (
        summary["Week"].dropna().mode().iloc[0]
        if not summary["Week"].dropna().empty
        else None
    )
    itin_agg, itin_report = parse_itinerary_files(
        itinerary_files,
        expected_week_str=expected_week_str,
        return_report=True,
    )
    if itin_agg is not None and not itin_agg.empty:
        tid_lookup = {
            str(r["Transporter_Id"]).strip(): r
            for _, r in itin_agg.iterrows()
            if str(r.get("Transporter_Id", "")).strip()
        }
        name_lookup = {
            str(r["Driver_Norm"]).strip(): r
            for _, r in itin_agg.iterrows()
            if str(r.get("Driver_Norm", "")).strip()
        }
        for idx, row in summary.iterrows():
            tid = str(row.get("Transporter ID", "")).strip()
            d_norm = normalize_name(row.get("Driver Name", ""))
            matched_row = tid_lookup.get(tid) if tid else None
            if matched_row is None and d_norm:
                matched_row = name_lookup.get(d_norm)
            if matched_row is not None:
                for pc in pace_cols:
                    summary.loc[idx, pc] = matched_row.get(pc, float("nan"))

    incidents_df = load_local_incidents_log()
    summary["Recognition_Eligible"] = True
    summary["Ineligibility_Reason"] = "Eligible"

    if (
        incidents_df is not None
        and not incidents_df.empty
        and "Driver Name" in incidents_df.columns
        and "Severity" in incidents_df.columns
    ):
        inc_match_keys = list(incidents_df["Driver Name"].dropna().unique())
        now_local = pd.Timestamp(get_local_now()).tz_localize(None)

        for idx, row in summary.iterrows():
            matched_inc_name = find_best_driver_match(row["Driver Name"], inc_match_keys, threshold=0.82)
            if matched_inc_name:
                driver_incs = incidents_df[incidents_df["Driver Name"] == matched_inc_name].copy()
                driver_incs["Parsed_Date"] = pd.to_datetime(driver_incs["Date"], errors="coerce")

                total_inc_penalty = 0.0
                ineligible = False
                reason = "Eligible"

                for _, inc in driver_incs.iterrows():
                    sev_str = str(inc["Severity"]).upper()

                    if "MINOR" in sev_str:
                        total_inc_penalty += 3.0
                    elif "MODERATE" in sev_str:
                        total_inc_penalty += 6.0
                    elif "SEVERE" in sev_str:
                        total_inc_penalty += 10.0
                    elif "CRITICAL" in sev_str:
                        total_inc_penalty += 15.0

                    inc_date = inc["Parsed_Date"]
                    if pd.notna(inc_date):
                        if getattr(inc_date, "tzinfo", None) is not None:
                            inc_date = inc_date.tz_localize(None)
                        diff_days = (now_local - inc_date).days

                        if "MINOR" in sev_str and diff_days <= 7:
                            ineligible = True
                            reason = "Ineligible: Minor incident within past week"
                        elif "MODERATE" in sev_str and diff_days <= 14:
                            ineligible = True
                            reason = "Ineligible: Moderate incident within past 2 weeks"
                        elif "SEVERE" in sev_str and diff_days <= 30:
                            ineligible = True
                            reason = "Ineligible: Severe incident within past month"
                        elif "CRITICAL" in sev_str:
                            ineligible = True
                            reason = "Permanently Ineligible (Critical incident on record)"
                    else:
                        if "CRITICAL" in sev_str:
                            ineligible = True
                            reason = "Permanently Ineligible (Critical incident on record)"

                summary.loc[idx, "incident_penalty"] = total_inc_penalty
                if ineligible:
                    summary.loc[idx, "Recognition_Eligible"] = False
                    summary.loc[idx, "Ineligibility_Reason"] = reason

    rescues_df = load_local_rescues_log()
    if rescues_df is not None and not rescues_df.empty:
        for idx, row in summary.iterrows():
            d_name = row["Driver Name"]

            matched_rescued = rescues_df[
                rescues_df["Rescued Driver"].apply(lambda x: find_best_driver_match(x, [d_name]) == d_name)
            ]
            if not matched_rescued.empty:
                penalized_rescues = _filter_penalized_rescues(matched_rescued)
                rescue_count = len(penalized_rescues)
                if rescue_count > 0:
                    summary.loc[idx, "Times Rescued"] = rescue_count
                    summary.loc[idx, "rescue_received_penalty"] = float(rescue_count * 5.0)

            matched_rescuer = rescues_df[
                rescues_df["Rescuer Driver"].apply(lambda x: find_best_driver_match(x, [d_name]) == d_name)
            ]
            if not matched_rescuer.empty:
                if "Rescuer Type" in matched_rescuer.columns:
                    eligible_rescues = matched_rescuer[
                        ~matched_rescuer["Rescuer Type"].astype(str).str.lower().str.contains("sweeper", na=False)
                    ]
                    performed_count = len(eligible_rescues)
                else:
                    performed_count = len(matched_rescuer)

                if performed_count > 0:
                    summary.loc[idx, "Rescues Performed"] = performed_count
                    summary.loc[idx, "rescue_performed_bonus"] = float(performed_count * 5.0)

    summary["Total_Raw_Penalty"] = (
        summary["cdf_penalty"]
        + summary["conc_penalty"]
        + summary["rts_penalty"]
        + summary["dvic_penalty"]
        + summary["incident_penalty"]
        + summary["rescue_received_penalty"]
    )

    mean_team_pkgs = summary["Packages Delivered"].mean()
    if mean_team_pkgs <= 0:
        mean_team_pkgs = 1.0

    summary["Volume_Exposure_Factor"] = (
        mean_team_pkgs / summary["Packages Delivered"].replace(0, mean_team_pkgs)
    ).clip(lower=0.5, upper=1.25)
    summary["Normalized_Penalty"] = summary["Total_Raw_Penalty"] * summary["Volume_Exposure_Factor"]

    summary["Granular_Quality_Score"] = (
        100.0 - summary["Normalized_Penalty"] + summary["rescue_performed_bonus"]
    ).clip(lower=0.0, upper=100.0)
    summary["Unified_Composite_Score"] = (0.60 * summary["Overall Score"]) + (
        0.40 * summary["Granular_Quality_Score"]
    )
    summary["Unified_Composite_Score"] = summary["Unified_Composite_Score"].round(2)

    summary = summary.rename(
        columns={
            "cdf_penalty": "CDF_Penalty",
            "conc_penalty": "Concessions_Penalty",
            "rts_penalty": "RTS_Penalty",
            "dvic_penalty": "DVIC_Penalty",
            "incident_penalty": "Incident_Penalty",
            "rescue_received_penalty": "Rescue_Penalty",
        }
    )

    drop_cols = [
        "match_key",
        "rescue_performed_bonus",
        "Total_Raw_Penalty",
        "Volume_Exposure_Factor",
        "Normalized_Penalty",
    ]
    result_df = summary.drop(columns=[c for c in drop_cols if c in summary.columns])
    return (result_df, itin_report) if return_itinerary_report else result_df


def append_to_master_scorecards_ledger(new_scorecard_df):
    if new_scorecard_df is None or new_scorecard_df.empty:
        return pd.DataFrame()

    existing_df = load_dataframe_auto(SCORECARDS_PATH)

    if not existing_df.empty:
        try:
            combined_df = pd.concat([existing_df, new_scorecard_df], ignore_index=True)
            combined_df = combined_df.drop_duplicates(
                subset=["Week", "Driver Name"], keep="last"
            ).reset_index(drop=True)
        except Exception as e:
            print(f"Error combining existing scorecards ledger: {e}")
            combined_df = new_scorecard_df
    else:
        combined_df = new_scorecard_df

    safe_save_dataframe(combined_df, SCORECARDS_PATH)
    return combined_df


def get_all_time_leaderboard(
    master_scorecards_df, min_lifetime_deliveries=1000, active_drivers_only=False, drivers_df=None
):
    cols_order = [
        "All-Time Rank",
        "Driver Name",
        "Weeks_Tracked",
        "Career_Avg_DQI",
        "Highest_DQI",
        "Lowest_DQI",
        "Lifetime_Packages",
        "Total Rescued",
        "Total Rescues Performed",
        "Recognition Status",
        "Latest_Standing",
    ]

    if master_scorecards_df is None or master_scorecards_df.empty:
        return pd.DataFrame(columns=cols_order)

    df = master_scorecards_df.copy()

    if active_drivers_only and drivers_df is not None and not drivers_df.empty:
        if "Status" in drivers_df.columns and "Driver Name" in drivers_df.columns:
            inactive_names = set(
                drivers_df[drivers_df["Status"].astype(str).str.upper() == "INACTIVE"][
                    "Driver Name"
                ]
                .astype(str)
                .str.strip()
                .unique()
            )
            df = df[~df["Driver Name"].astype(str).str.strip().isin(inactive_names)].copy()

    if df.empty:
        return pd.DataFrame(columns=cols_order)

    score_col = "Unified_Composite_Score" if "Unified_Composite_Score" in df.columns else "Overall Score"

    df[score_col] = pd.to_numeric(
        df[score_col].astype(str).str.replace("%", ""), errors="coerce"
    ).fillna(0.0)
    df["Packages Delivered"] = pd.to_numeric(df.get("Packages Delivered", 0), errors="coerce").fillna(0)
    df["weighted_score_prod"] = df[score_col] * df["Packages Delivered"]

    df = df.sort_values(by=["Week"], ascending=True)

    incidents_df = load_local_incidents_log()
    permanently_disqualified = set()
    if incidents_df is not None and not incidents_df.empty and "Driver Name" in incidents_df.columns:
        for _, inc in incidents_df.iterrows():
            if "CRITICAL" in str(inc["Severity"]).upper():
                matched_n = find_best_driver_match(inc["Driver Name"], list(df["Driver Name"].unique()))
                if matched_n:
                    permanently_disqualified.add(matched_n)

    rescues_df = load_local_rescues_log()

    records = []
    for d_name, group in df.groupby("Driver Name"):
        weeks_cnt = group["Week"].nunique()
        tot_pkgs = int(group["Packages Delivered"].sum())

        career_avg = (group["weighted_score_prod"].sum() / tot_pkgs) if tot_pkgs > 0 else group[score_col].mean()

        highest = group[score_col].max()
        lowest = group[score_col].min()
        latest_standing = group["Overall Standing"].iloc[-1] if "Overall Standing" in group.columns else "N/A"

        total_rescued_career = int(group["Times Rescued"].sum()) if "Times Rescued" in group.columns else 0
        total_performed_career = int(group["Rescues Performed"].sum()) if "Rescues Performed" in group.columns else 0

        if rescues_df is not None and not rescues_df.empty:
            if "Rescued Driver" in rescues_df.columns:
                r_match = rescues_df[
                    rescues_df["Rescued Driver"].apply(lambda x: find_best_driver_match(x, [d_name]) == d_name)
                ]
                total_rescued_career = len(_filter_penalized_rescues(r_match))
            if "Rescuer Driver" in rescues_df.columns:
                p_match = rescues_df[
                    rescues_df["Rescuer Driver"].apply(lambda x: find_best_driver_match(x, [d_name]) == d_name)
                ]
                if "Rescuer Type" in p_match.columns:
                    eligible_p = p_match[
                        ~p_match["Rescuer Type"].astype(str).str.lower().str.contains("sweeper", na=False)
                    ]
                    total_performed_career = len(eligible_p)
                else:
                    total_performed_career = len(p_match)

        rec_status = "Eligible"
        if d_name in permanently_disqualified:
            rec_status = "Disqualified (Critical Incident)"
        elif "Recognition_Eligible" in group.columns and not group["Recognition_Eligible"].all():
            rec_status = "Temporarily Ineligible"

        records.append(
            {
                "Driver Name": d_name,
                "Weeks_Tracked": weeks_cnt,
                "Career_Avg_DQI": round(career_avg, 2),
                "Highest_DQI": round(highest, 2),
                "Lowest_DQI": round(lowest, 2),
                "Lifetime_Packages": tot_pkgs,
                "Total Rescued": total_rescued_career,
                "Total Rescues Performed": total_performed_career,
                "Recognition Status": rec_status,
                "Latest_Standing": latest_standing,
            }
        )

    leaderboard = pd.DataFrame(records)

    if leaderboard.empty:
        return pd.DataFrame(columns=cols_order)

    eligible_df = leaderboard[leaderboard["Lifetime_Packages"] >= min_lifetime_deliveries].copy()
    unranked_df = leaderboard[leaderboard["Lifetime_Packages"] < min_lifetime_deliveries].copy()

    eligible_df = eligible_df.sort_values(
        by=["Career_Avg_DQI", "Lifetime_Packages"], ascending=[False, False]
    ).reset_index(drop=True)
    eligible_df["All-Time Rank"] = (eligible_df.index + 1).astype(str)

    unranked_df = unranked_df.sort_values(
        by=["Lifetime_Packages", "Career_Avg_DQI"], ascending=[False, False]
    ).reset_index(drop=True)
    unranked_df["All-Time Rank"] = "Unranked (< 1k Delivered)"

    final_leaderboard = pd.concat([eligible_df, unranked_df], ignore_index=True)
    return final_leaderboard[cols_order]


# ---------------------------------------------------------
# DISCORD PRIVATE THREAD SCORECARD PUSH HELPERS
# ---------------------------------------------------------
def _clean_discord_id(val) -> str:
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if s.lower() in ["", "nan", "none", "null", "<na>"]:
        return ""
    try:
        if "e" in s.lower() or "." in s:
            s = str(int(float(s)))
    except Exception:
        pass
    if s.endswith(".0"):
        s = s[:-2]
    return re.sub(r"\D", "", s)


def _save_roster_preserving_discord_ids(roster_df: pd.DataFrame):
    for col in ["Discord_ID", "Scorecard_Thread_ID"]:
        if col in roster_df.columns:
            roster_df[col] = roster_df[col].apply(_clean_discord_id).astype(str)
    if "Last_Scorecard_Week_Sent" in roster_df.columns:
        roster_df["Last_Scorecard_Week_Sent"] = (
            roster_df["Last_Scorecard_Week_Sent"].fillna("").astype(str).str.strip()
        )
    safe_save_dataframe(roster_df, MASTER_DRIVERS_PATH)


def _discord_request_with_retry(method: str, url: str, headers: dict, json_payload=None, max_retries=3):
    for attempt in range(max_retries):
        m = method.upper()
        if m == "GET":
            res = requests.get(url, headers=headers, timeout=15)
        elif m == "POST":
            res = requests.post(url, headers=headers, json=json_payload, timeout=15)
        elif m == "PUT":
            res = requests.put(url, headers=headers, timeout=15)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

        if res.status_code == 429 and attempt < max_retries - 1:
            try:
                retry_after = float(res.json().get("retry_after", 1.5))
            except Exception:
                retry_after = 1.5
            time.sleep(min(retry_after + 0.25, 6.0))
            continue

        res.raise_for_status()
        return res


def _fetch_existing_scorecard_threads(bot_token: str, channel_id: str) -> dict:
    headers = {"Authorization": f"Bot {bot_token}"}
    thread_map = {}

    try:
        chan_res = _discord_request_with_retry(
            "GET",
            f"https://discord.com/api/v10/channels/{channel_id}",
            headers=headers,
        )
        guild_id = chan_res.json().get("guild_id")
    except Exception:
        guild_id = None

    if guild_id:
        try:
            act_res = _discord_request_with_retry(
                "GET",
                f"https://discord.com/api/v10/guilds/{guild_id}/threads/active",
                headers=headers,
            )
            for t in act_res.json().get("threads", []):
                if str(t.get("parent_id", "")) == str(channel_id):
                    key = str(t.get("name", "")).strip().lower()
                    if key and key not in thread_map:
                        thread_map[key] = str(t["id"])
        except Exception:
            pass

    try:
        arch_res = _discord_request_with_retry(
            "GET",
            f"https://discord.com/api/v10/channels/{channel_id}/threads/archived/private?limit=100",
            headers=headers,
        )
        for t in arch_res.json().get("threads", []):
            key = str(t.get("name", "")).strip().lower()
            if key and key not in thread_map:
                thread_map[key] = str(t["id"])
    except Exception:
        pass

    return thread_map


def _thread_already_has_week(bot_token: str, thread_id: str, week_str: str) -> bool:
    headers = {"Authorization": f"Bot {bot_token}"}
    marker = f"Weekly Scorecard — {str(week_str).strip()}"
    try:
        res = _discord_request_with_retry(
            "GET",
            f"https://discord.com/api/v10/channels/{thread_id}/messages?limit=3",
            headers=headers,
        )
        for msg in res.json():
            if marker in str(msg.get("content", "")):
                return True
    except Exception:
        pass
    return False


def format_private_driver_scorecard_message(
    row: pd.Series,
    week_str: str,
    attendance_df: pd.DataFrame = None,
    incidents_df: pd.DataFrame = None,
) -> str:
    driver_name = str(row.get("Driver Name", "Driver")).strip()
    standing = str(row.get("Overall Standing", "N/A")).strip()
    pkgs = int(pd.to_numeric(row.get("Packages Delivered", 0), errors="coerce") or 0)
    fico = float(pd.to_numeric(row.get("FICO", 0), errors="coerce") or 0.0)
    pod_str = str(row.get("POD %", "")).strip()
    rescues_perf = int(pd.to_numeric(row.get("Rescues Performed", 0), errors="coerce") or 0)
    times_rescued = int(pd.to_numeric(row.get("Times Rescued", 0), errors="coerce") or 0)

    lines = [
        f"📊 **Weekly Scorecard — {week_str}**",
        f"Hi **{driver_name}**, here is your private weekly performance & coaching summary:",
        "",
        "**📈 Weekly Snapshot**",
        f"• **Overall Standing:** **{standing}**",
        f"• **Packages Delivered:** **{pkgs:,}**",
    ]
    if fico > 0:
        lines.append(f"• **FICO Safety Score:** **{fico:.0f}**")
    if pod_str and pod_str.lower() not in ["nan", "none", ""]:
        lines.append(f"• **POD %:** **{pod_str}**")
    if rescues_perf > 0 or times_rescued > 0:
        lines.append(
            f"• **Rescues Performed:** **{rescues_perf}** | **Times Rescued:** **{times_rescued}**"
        )

    avg_sph = pd.to_numeric(row.get("Avg_SPH"), errors="coerce")
    avg_ot = pd.to_numeric(row.get("Avg_Overtime_Min"), errors="coerce")
    avg_stem = pd.to_numeric(row.get("Avg_Outbound_Stem_Diff_Min"), errors="coerce")
    if pd.notna(avg_sph) or pd.notna(avg_ot) or pd.notna(avg_stem):
        pace_parts = []
        if pd.notna(avg_sph):
            pace_parts.append(f"SPH: **{avg_sph:.1f}**")
        if pd.notna(avg_ot):
            pace_parts.append(f"Ahead/Behind: **{avg_ot:+.0f} min**")
        if pd.notna(avg_stem):
            pace_parts.append(f"Outbound Stem Diff: **{avg_stem:+.0f} min**")
        lines.append("• **Pace Summary:** " + " | ".join(pace_parts))

    coaching_items = []

    cdf_pen = float(pd.to_numeric(row.get("CDF_Penalty", 0), errors="coerce") or 0.0)
    cdf_cnt = int(pd.to_numeric(row.get("CDF_Count", 0), errors="coerce") or 0)
    if cdf_cnt > 0:
        lbl = "feedback" if cdf_cnt == 1 else "feedbacks"
        coaching_items.append(f"• **Customer Delivery Feedback (CDF):** {cdf_cnt} negative {lbl}")
    elif cdf_pen > 0:
        coaching_items.append("• **Customer Delivery Feedback (CDF):** Negative feedback recorded")

    conc_pen = float(pd.to_numeric(row.get("Concessions_Penalty", 0), errors="coerce") or 0.0)
    conc_cnt = int(pd.to_numeric(row.get("Concessions_Count", 0), errors="coerce") or 0)
    if conc_cnt > 0:
        lbl = "DNR / concession" if conc_cnt == 1 else "DNRs / concessions"
        coaching_items.append(f"• **Delivery Concessions / DNRs:** {conc_cnt} {lbl}")
    elif conc_pen > 0:
        coaching_items.append("• **Delivery Concessions / DNRs:** Concession(s) recorded")

    rts_pen = float(pd.to_numeric(row.get("RTS_Penalty", 0), errors="coerce") or 0.0)
    rts_cnt = int(pd.to_numeric(row.get("RTS_Count", 0), errors="coerce") or 0)
    if rts_cnt > 0:
        lbl = "improper RTS attempt" if rts_cnt == 1 else "improper RTS attempts"
        coaching_items.append(f"• **RTS Compliance:** {rts_cnt} {lbl}")
    elif rts_pen > 0:
        coaching_items.append("• **RTS Compliance:** Improper RTS attempt / missing contact")

    dvic_pen = float(pd.to_numeric(row.get("DVIC_Penalty", 0), errors="coerce") or 0.0)
    dvic_cnt = int(pd.to_numeric(row.get("DVIC_Count", 0), errors="coerce") or 0)
    if dvic_cnt == 0 and dvic_pen > 0:
        dvic_cnt = int(round(dvic_pen / 5.0))
    if dvic_cnt > 0:
        lbl = "rushed inspection" if dvic_cnt == 1 else "rushed inspections"
        coaching_items.append(f"• **DVIC Pre-Trip Inspections:** {dvic_cnt} {lbl} (< 90s)")

    if times_rescued > 0:
        lbl = "time" if times_rescued == 1 else "times"
        coaching_items.append(
            f"• **Rescues Received:** Rescued **{times_rescued}** {lbl} (pace / behind on route)"
        )

    _, _, w_start, w_end = _amazon_week_to_month_info(week_str)

    if (
        attendance_df is not None
        and not attendance_df.empty
        and "Driver Name" in attendance_df.columns
        and w_start
        and w_end
    ):
        att_names = list(attendance_df["Driver Name"].dropna().unique())
        matched_att = find_best_driver_match(driver_name, att_names, threshold=0.82)
        if matched_att:
            d_att = attendance_df[attendance_df["Driver Name"] == matched_att].copy()
            d_att["_dt"] = pd.to_datetime(d_att.get("Date"), errors="coerce").dt.date
            wk_att = d_att[(d_att["_dt"] >= w_start) & (d_att["_dt"] <= w_end)]
            if not wk_att.empty:
                att_lines = []
                for _, a_row in wk_att.iterrows():
                    dt_lbl = str(a_row.get("Date", "")).strip()
                    inf_type = str(a_row.get("Infraction Type", "Attendance")).strip()
                    notes = str(a_row.get("Notes", "")).strip()
                    extra = f" — {notes}" if notes and notes.lower() != "nan" else ""
                    att_lines.append(f"  - *{dt_lbl}: {inf_type}{extra}*")
                coaching_items.append(
                    f"• **Attendance ({len(wk_att)}):**\n" + "\n".join(att_lines)
                )

    if (
        incidents_df is not None
        and not incidents_df.empty
        and "Driver Name" in incidents_df.columns
        and w_start
        and w_end
    ):
        inc_names = list(incidents_df["Driver Name"].dropna().unique())
        matched_inc = find_best_driver_match(driver_name, inc_names, threshold=0.82)
        if matched_inc:
            d_inc = incidents_df[incidents_df["Driver Name"] == matched_inc].copy()
            d_inc["_dt"] = pd.to_datetime(d_inc.get("Date"), errors="coerce").dt.date
            wk_inc = d_inc[(d_inc["_dt"] >= w_start) & (d_inc["_dt"] <= w_end)]
            if not wk_inc.empty:
                inc_lines = []
                for _, i_row in wk_inc.iterrows():
                    dt_lbl = str(i_row.get("Date", "")).strip()
                    cat = str(i_row.get("Category", "Incident")).strip()
                    detail = str(i_row.get("Infraction / Detail", "")).strip()
                    extra = f" — {detail}" if detail and detail.lower() != "nan" else ""
                    inc_lines.append(f"  - *{dt_lbl}: {cat}{extra}*")
                coaching_items.append(
                    f"• **Incidents Logged ({len(wk_inc)}):**\n" + "\n".join(inc_lines)
                )

    lines.append("")
    lines.append("**🎯 Coaching Breakdown — Items That Counted Against You**")
    if coaching_items:
        lines.extend(coaching_items)
    else:
        lines.append("• 🎉 **Clean week!** Nothing counted against your score—keep up the great work!")

    elig = bool(row.get("Recognition_Eligible", True))
    reason = str(row.get("Ineligibility_Reason", "")).strip()
    if not elig and reason and reason.lower() != "eligible":
        lines.append(f"\n⚠️ **Recognition Status:** {reason}")

    return "\n".join(lines)


def create_private_scorecard_thread(
    bot_token: str,
    channel_id: str,
    driver_name: str,
    discord_user_id: str,
):
    headers = {
        "Authorization": f"Bot {bot_token}",
        "Content-Type": "application/json",
    }
    url = f"https://discord.com/api/v10/channels/{channel_id}/threads"
    payload = {
        "name": f"{driver_name} - Scorecards"[:95],
        "type": 12,
        "invitable": False,
        "auto_archive_duration": 10080,
    }
    res = _discord_request_with_retry("POST", url, headers=headers, json_payload=payload)
    thread_id = str(res.json()["id"])

    time.sleep(0.4)
    add_url = f"https://discord.com/api/v10/channels/{thread_id}/thread-members/{discord_user_id}"
    member_warning = None
    try:
        _discord_request_with_retry("PUT", add_url, headers=headers)
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else None
        if status_code == 404:
            member_warning = f"Could not add Discord ID {discord_user_id} (404 Not Found — verify ID / server membership)"
        else:
            member_warning = f"Could not add Discord ID {discord_user_id}: {e}"

    return thread_id, member_warning


def post_scorecard_to_thread(bot_token: str, thread_id: str, message_text: str):
    headers = {
        "Authorization": f"Bot {bot_token}",
        "Content-Type": "application/json",
    }
    url = f"https://discord.com/api/v10/channels/{thread_id}/messages"
    _discord_request_with_retry("POST", url, headers=headers, json_payload={"content": message_text})


def push_weekly_scorecards_to_discord(
    week_df: pd.DataFrame,
    drivers_df: pd.DataFrame,
    week_str: str,
    bot_token: str = None,
    channel_id: str = None,
    progress_callback=None,
    batch_limit: int = None,
) -> dict:
    token = (bot_token or os.environ.get("DISCORD_BOT_TOKEN", "")).strip()
    chan_id = (channel_id or os.environ.get("SCORECARDS_CHANNEL_ID", "")).strip()

    if not token or not chan_id:
        return {
            "ok": False,
            "error": "Missing DISCORD_BOT_TOKEN or SCORECARDS_CHANNEL_ID.",
            "sent": 0,
            "created_threads": 0,
            "skipped_no_id": [],
            "failed": [],
            "updated_drivers_df": drivers_df,
        }

    if drivers_df is None or drivers_df.empty:
        return {
            "ok": False,
            "error": "Master driver directory is empty.",
            "sent": 0,
            "created_threads": 0,
            "skipped_no_id": [],
            "failed": [],
            "updated_drivers_df": drivers_df,
        }

    roster = drivers_df.copy()
    for col in ["Discord_ID", "Scorecard_Thread_ID"]:
        if col not in roster.columns:
            roster[col] = ""
        else:
            roster[col] = roster[col].apply(_clean_discord_id)

    if "Last_Scorecard_Week_Sent" not in roster.columns:
        roster["Last_Scorecard_Week_Sent"] = ""
    else:
        roster["Last_Scorecard_Week_Sent"] = (
            roster["Last_Scorecard_Week_Sent"].fillna("").astype(str).str.strip()
        )

    existing_threads = _fetch_existing_scorecard_threads(token, chan_id)
    attendance_df = load_local_attendance_log()
    incidents_df = load_local_incidents_log()

    roster_names = roster["Driver Name"].astype(str).str.strip().tolist()
    sent_count = 0
    created_threads = 0
    skipped_no_id = []
    failed = []
    roster_dirty = False
    target_week = str(week_str).strip()

    total = len(week_df)
    try:
        for step, (_, s_row) in enumerate(week_df.iterrows(), start=1):
            sc_driver_name = str(s_row.get("Driver Name", "")).strip()
            if progress_callback:
                progress_callback(step, total, sc_driver_name)

            matched_name = find_best_driver_match(sc_driver_name, roster_names, threshold=0.82)
            if not matched_name:
                skipped_no_id.append(f"{sc_driver_name} (not in roster)")
                continue

            match_mask = roster["Driver Name"].astype(str).str.strip() == matched_name
            d_row = roster[match_mask].iloc[0]

            if str(d_row.get("Status", "")).strip().upper() == "INACTIVE":
                continue

            discord_id = _clean_discord_id(d_row.get("Discord_ID", ""))
            if not discord_id:
                skipped_no_id.append(matched_name)
                continue

            expected_thread_key = f"{matched_name} - Scorecards"[:95].strip().lower()
            thread_id = _clean_discord_id(d_row.get("Scorecard_Thread_ID", ""))
            if not thread_id and expected_thread_key in existing_threads:
                thread_id = existing_threads[expected_thread_key]
                roster.loc[match_mask, "Scorecard_Thread_ID"] = str(thread_id)
                roster_dirty = True

            if str(d_row.get("Last_Scorecard_Week_Sent", "")).strip() == target_week:
                continue
            if thread_id and _thread_already_has_week(token, thread_id, target_week):
                roster.loc[match_mask, "Last_Scorecard_Week_Sent"] = target_week
                roster_dirty = True
                continue

            if batch_limit and sent_count >= batch_limit:
                break

            msg_text = format_private_driver_scorecard_message(
                s_row,
                week_str,
                attendance_df=attendance_df,
                incidents_df=incidents_df,
            )

            try:
                if not thread_id:
                    thread_id, member_warn = create_private_scorecard_thread(
                        bot_token=token,
                        channel_id=chan_id,
                        driver_name=matched_name,
                        discord_user_id=discord_id,
                    )
                    roster.loc[match_mask, "Scorecard_Thread_ID"] = str(thread_id)
                    existing_threads[expected_thread_key] = str(thread_id)
                    created_threads += 1
                    roster_dirty = True
                    if member_warn:
                        failed.append(f"{matched_name}: {member_warn}")

                post_scorecard_to_thread(bot_token=token, thread_id=thread_id, message_text=msg_text)
                roster.loc[match_mask, "Last_Scorecard_Week_Sent"] = target_week
                roster_dirty = True
                sent_count += 1
                time.sleep(0.35)
            except Exception as e:
                failed.append(f"{matched_name}: {e}")
    finally:
        if roster_dirty:
            _save_roster_preserving_discord_ids(roster)
            load_local_drivers.clear()

    return {
        "ok": True,
        "error": "",
        "sent": sent_count,
        "created_threads": created_threads,
        "skipped_no_id": skipped_no_id,
        "failed": failed,
        "updated_drivers_df": roster,
    }
