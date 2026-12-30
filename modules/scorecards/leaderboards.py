import datetime
import pandas as pd
from engine import load_local_incidents_log, load_local_rescues_log

from .common import (
    _amazon_week_to_month_info,
    _filter_penalized_rescues,
    find_best_driver_match,
)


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
