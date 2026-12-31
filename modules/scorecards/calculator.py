import re
import pandas as pd
from engine import (
    SCORECARDS_PATH,
    get_local_now,
    load_dataframe_auto,
    load_local_incidents_log,
    load_local_rescues_log,
    safe_save_dataframe,
)

from .common import (
    _amazon_week_to_month_info,
    _filter_penalized_rescues,
    find_best_driver_match,
    normalize_name,
)
from .itineraries import parse_itinerary_files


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
    summary["pace_penalty"] = 0.0
    summary["pace_bonus"] = 0.0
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

    # Calculate Pace Bonus & Penalty from Cortex Itinerary Averages
    for idx, row in summary.iterrows():
        rt_cnt = pd.to_numeric(row.get("Itin_Routes_Count"), errors="coerce")
        if pd.isna(rt_cnt) or rt_cnt < 1:
            continue

        avg_ot = pd.to_numeric(row.get("Avg_Overtime_Min"), errors="coerce")
        avg_dep_diff = pd.to_numeric(row.get("Avg_Dep_Diff_Min"), errors="coerce")
        avg_stem_diff = pd.to_numeric(row.get("Avg_Outbound_Stem_Diff_Min"), errors="coerce")

        p_bonus = 0.0
        p_penalty = 0.0

        if pd.notna(avg_ot):
            if avg_ot <= -30.0:
                p_bonus = 3.0
            elif avg_ot <= -15.0:
                p_bonus = 1.5
            elif avg_ot > 45.0:
                p_penalty += 9.0
            elif avg_ot > 30.0:
                p_penalty += 6.0
            elif avg_ot > 15.0:
                p_penalty += 3.0

        # Slow roll-out penalty: adjusted outbound stem diff > +10 min after removing station delay
        if pd.notna(avg_stem_diff):
            station_delay = max(0.0, float(avg_dep_diff)) if pd.notna(avg_dep_diff) else 0.0
            adj_stem_diff = float(avg_stem_diff) - station_delay
            if adj_stem_diff > 10.0:
                p_penalty += 2.0

        summary.loc[idx, "pace_bonus"] = p_bonus
        summary.loc[idx, "pace_penalty"] = min(11.0, p_penalty)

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
        # Filter rescues strictly to the target Amazon week
        w_start = w_end = None
        if expected_week_str:
            _, _, w_start, w_end = _amazon_week_to_month_info(expected_week_str)

        if w_start and w_end and "Date" in rescues_df.columns:
            r_dates = pd.to_datetime(rescues_df["Date"], errors="coerce").dt.date
            rescues_df = rescues_df[(r_dates >= w_start) & (r_dates <= w_end)].copy()

    if rescues_df is not None and not rescues_df.empty:
        for idx, row in summary.iterrows():
            d_name = row["Driver Name"]

            if "Rescued Driver" in rescues_df.columns:
                matched_rescued = rescues_df[
                    rescues_df["Rescued Driver"].apply(lambda x: find_best_driver_match(x, [d_name]) == d_name)
                ]
                if not matched_rescued.empty:
                    penalized_rescues = _filter_penalized_rescues(matched_rescued)
                    rescue_count = len(penalized_rescues)
                    if rescue_count > 0:
                        summary.loc[idx, "Times Rescued"] = rescue_count
                        summary.loc[idx, "rescue_received_penalty"] = float(rescue_count * 5.0)

            if "Rescuer Driver" in rescues_df.columns:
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

    # Pace_Penalty and Pace_Bonus are already per-route averages, so apply directly
    summary["Granular_Quality_Score"] = (
        100.0
        - summary["Normalized_Penalty"]
        - summary["pace_penalty"]
        + summary["pace_bonus"]
        + summary["rescue_performed_bonus"]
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
            "pace_penalty": "Pace_Penalty",
            "pace_bonus": "Pace_Bonus",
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
