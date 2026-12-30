from difflib import SequenceMatcher
import re
import pandas as pd


def _clean_id_str(val) -> str:
    """Strips trailing .0/.00 float artifacts and whitespace from IDs/case numbers."""
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if s.upper() in ["NAN", "NONE", "NAT", "NULL", "<NA>"]:
        return ""
    s = re.sub(r"\.0+$", "", s)
    return s


def _normalize_driver_tokens(name_str: str) -> str:
    """Normalizes driver name strings into 'first last' lowercase tokens for matching."""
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


def resolve_canonical_driver_name(
    raw_name: str,
    drivers_df: pd.DataFrame,
    transporter_id: str = "",
    similarity_threshold: float = 0.85,
) -> str:
    """
    Maps a raw Cortex driver name/Transporter ID to the canonical Driver Name
    in master_drivers.xlsx, falling back to cleaned 'First Last' format if not found.
    """
    if pd.isna(raw_name) or not str(raw_name).strip():
        return ""

    clean_raw = str(raw_name).strip()
    if "," in clean_raw:
        parts = [p.strip() for p in clean_raw.split(",", 1)]
        if len(parts) == 2 and parts[0] and parts[1]:
            clean_raw = f"{parts[1]} {parts[0]}"

    if (
        drivers_df is None
        or drivers_df.empty
        or "Driver Name" not in drivers_df.columns
    ):
        return clean_raw

    # 1. Exact Transporter ID match (highest priority)
    clean_tid = (
        ""
        if pd.isna(transporter_id)
        else str(transporter_id).strip().upper()
    )
    if (
        clean_tid
        and clean_tid not in ["NAN", "NONE", "NULL"]
        and "Transporter ID" in drivers_df.columns
    ):
        tid_series = (
            drivers_df["Transporter ID"].fillna("").astype(str).str.strip().str.upper()
        )
        tid_match = drivers_df[tid_series == clean_tid]
        if not tid_match.empty:
            canon = str(tid_match.iloc[0]["Driver Name"]).strip()
            if canon:
                return canon

    # 2. Exact case-insensitive full name match
    raw_lower = clean_raw.lower()
    for _, row in drivers_df.iterrows():
        known = str(row.get("Driver Name", "")).strip()
        if known and known.lower() == raw_lower:
            return known

    # 3. Normalized first+last token or fuzzy match (handles middle names / minor typos)
    raw_norm = _normalize_driver_tokens(clean_raw)
    if not raw_norm:
        return clean_raw

    best_match = None
    best_score = 0.0
    for _, row in drivers_df.iterrows():
        known = str(row.get("Driver Name", "")).strip()
        if not known:
            continue
        known_norm = _normalize_driver_tokens(known)
        if not known_norm:
            continue
        if raw_norm == known_norm:
            return known
        ratio = SequenceMatcher(None, raw_norm, known_norm).ratio()
        if ratio >= similarity_threshold and ratio > best_score:
            best_score = ratio
            best_match = known

    return best_match if best_match else clean_raw


def process_fleet_data(vans_df):
    """Cleans and normalizes master_fleet.xlsx columns with standardized headers and UP/DOWN status values."""
    if vans_df is None or vans_df.empty:
        return pd.DataFrame()

    df = vans_df.copy()

    # Identify source columns flexibly
    bumper_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["bumper #", "bumper", "vehiclename", "van bumper"]),
        df.columns[0],
    )
    st_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["st", "servicetype", "size bracket"]),
        None,
    )
    status_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["status", "status_clean"]),
        None,
    )
    vin_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["vin", "vin_clean"]),
        None,
    )
    driven_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["last driven", "last_driven", "driven date"]),
        None,
    )
    remarks_col = next(
        (c for c in df.columns if str(c).strip().lower() in ["remarks", "notes", "remark"]),
        None,
    )

    def clean_status(val):
        s = _clean_id_str(val).upper()
        return "DOWN" if s == "DOWN" else "UP"

    out = pd.DataFrame()
    out["Van Bumper"] = df[bumper_col].apply(_clean_id_str) if bumper_col else "UNNAMED"
    out["VIN"] = df[vin_col].apply(_clean_id_str) if vin_col else out["Van Bumper"]
    out["Size Bracket"] = df[st_col].astype(str).str.strip().str.upper() if st_col else "M"
    out["Status"] = df[status_col].apply(clean_status) if status_col else "UP"
    out["Last Driven"] = df[driven_col].apply(_clean_id_str) if driven_col else ""
    out["Remarks"] = df[remarks_col].apply(_clean_id_str) if remarks_col else ""

    if "priority_rank" in df.columns:
        out["priority_rank"] = pd.to_numeric(df["priority_rank"], errors="coerce").fillna(10).astype(int)

    return out


def process_phone_data(phones_df):
    """Cleans and standardizes master_phones.xlsx data, stripping any .0 float artifacts."""
    if phones_df is None or phones_df.empty:
        return pd.DataFrame(columns=["device_clean", "number_clean", "status_clean"])

    df = phones_df.copy()
    device_col = next(
        (c for c in df.columns if "device" in str(c).lower() or "name" in str(c).lower() or "phone" in str(c).lower()),
        df.columns[0],
    )
    num_col = next(
        (c for c in df.columns if "number" in str(c).lower() or "phone" in str(c).lower()),
        df.columns[1] if len(df.columns) > 1 else df.columns[0],
    )
    status_col = next((c for c in df.columns if "status" in str(c).lower()), None)

    out = pd.DataFrame()
    out["device_clean"] = df[device_col].apply(_clean_id_str).astype(str)
    out["number_clean"] = df[num_col].apply(_clean_id_str).astype(str)
    out["status_clean"] = (
        df[status_col].fillna("ACTIVE").astype(str).str.strip().str.upper()
        if status_col
        else "ACTIVE"
    )
    return out


def process_driver_data(drivers_df):
    """Standardizes master_drivers.xlsx dataset preserving numeric score types."""
    if drivers_df is None or drivers_df.empty:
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
                "Discord_ID",
                "Scorecard_Thread_ID",
            ]
        )

    df = drivers_df.copy()
    cols = [str(c).strip() for c in df.columns]
    df.columns = cols

    name_col = next(
        (c for c in df.columns if "driver" in c.lower() or "name" in c.lower() or "associate" in c.lower()),
        df.columns[0],
    )
    trans_col = next((c for c in df.columns if "transporter" in c.lower()), None)
    phone_col = next((c for c in df.columns if "phone" in c.lower()), None)
    status_col = next((c for c in df.columns if "status" in c.lower()), None)
    role_col = next((c for c in df.columns if "role" in c.lower() or "position" in c.lower()), None)
    score_col = next((c for c in df.columns if "score" in c.lower() or "rank" in c.lower()), None)
    standing_col = next((c for c in df.columns if "standing" in c.lower() or "tier" in c.lower()), None)

    out = pd.DataFrame()
    out["Driver Name"] = df[name_col].fillna("").astype(str).str.strip()
    out["Transporter ID"] = df[trans_col].fillna("").astype(str).str.strip() if trans_col else ""
    out["Phone Number"] = df[phone_col].fillna("").astype(str).str.strip() if phone_col else ""
    out["Status"] = df[status_col].fillna("ACTIVE").astype(str).str.strip().str.upper() if status_col else "ACTIVE"
    out["Role"] = df[role_col].fillna("Driver Associate").astype(str).str.strip() if role_col else "Driver Associate"
    out["Hire Date"] = df["Hire Date"].fillna("").astype(str).str.strip() if "Hire Date" in df.columns else ""
    out["Preferred Shifts"] = (
        df["Preferred Shifts"].fillna("Any").astype(str).str.strip().replace("", "Any")
        if "Preferred Shifts" in df.columns
        else "Any"
    )
    out["Overall Score"] = pd.to_numeric(df[score_col], errors="coerce").fillna(100.0).astype(float) if score_col else 100.0
    out["Standing"] = df[standing_col].fillna("Fantastic").astype(str).str.strip() if standing_col else "Fantastic"

    # Preserve Discord IDs and Thread IDs as clean strings (prevents float/scientific notation)
    out["Discord_ID"] = (
        df["Discord_ID"].fillna("").astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
        if "Discord_ID" in df.columns
        else ""
    )
    out["Scorecard_Thread_ID"] = (
        df["Scorecard_Thread_ID"].fillna("").astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
        if "Scorecard_Thread_ID" in df.columns
        else ""
    )

    return out


def find_matching_phone(bumper, phone_map):
    """
    Strictly pairs a van bumper number to its matching ACTIVE mobile device ID
    (exact string match after stripping '.0' / whitespace, or leading-zero match).
    Leaves non-matching vans unassigned ('', '').
    """
    if not phone_map:
        return "", ""

    b_str = _clean_id_str(bumper)
    if not b_str or b_str.upper() == "UNASSIGNED":
        return "", ""

    if b_str in phone_map:
        return b_str, phone_map[b_str]

    b_no_zero = b_str.lstrip("0")
    if b_no_zero and b_no_zero in phone_map:
        return b_no_zero, phone_map[b_no_zero]

    return "", ""


def sync_live_roster_phones(roster_df, phones_df):
    """
    Re-syncs live roster Phone ID and Phone Number columns whenever the Master Phone Directory updates.
    Only assigns ACTIVE phones whose ID strictly matches the van bumper number (one-to-one).
    Unmatched vans are left blank/unassigned until manually selected.
    """
    if roster_df is None or roster_df.empty or phones_df is None or phones_df.empty:
        return roster_df

    p_clean = process_phone_data(phones_df)
    active_p = (
        p_clean[p_clean["status_clean"].astype(str).str.upper() == "ACTIVE"]
        if "status_clean" in p_clean.columns
        else p_clean
    )
    phone_map = {
        _clean_id_str(row["device_clean"]): _clean_id_str(row["number_clean"])
        for _, row in active_p.iterrows()
        if _clean_id_str(row["device_clean"])
    }

    updated_roster = roster_df.copy()
    used_phone_ids = set()

    for idx, row in updated_roster.iterrows():
        bumper = _clean_id_str(row.get("Van Bumper", ""))
        if bumper and bumper.upper() != "UNASSIGNED":
            pid, pnum = find_matching_phone(bumper, phone_map)
            if pid and pid not in used_phone_ids:
                updated_roster.at[idx, "Phone ID"] = pid
                updated_roster.at[idx, "Phone Number"] = pnum
                used_phone_ids.add(pid)
            else:
                updated_roster.at[idx, "Phone ID"] = ""
                updated_roster.at[idx, "Phone Number"] = ""
        else:
            updated_roster.at[idx, "Phone ID"] = ""
            updated_roster.at[idx, "Phone Number"] = ""

    return updated_roster
