import datetime
import re
from difflib import SequenceMatcher
import pandas as pd
from engine import get_local_now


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
    base_week = 1 if (yr >= 2027 or jan1.weekday() == 6) else 2

    week_start = first_sun + datetime.timedelta(weeks=(wk - base_week))
    week_end = week_start + datetime.timedelta(days=6)
    wednesday = week_start + datetime.timedelta(days=3)

    return (
        wednesday.strftime("%Y-%m"),
        wednesday.strftime("%B %Y"),
        week_start,
        week_end,
    )
