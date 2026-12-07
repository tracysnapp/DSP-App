from difflib import SequenceMatcher
import re
import pandas as pd


def normalize_person_name(name_str) -> str:
    """Normalizes a person's name to 'first last' lowercase alphabetic tokens."""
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
    threshold: float = 0.85,
) -> str:
    """
    Resolves a Cortex or imported driver name (which may contain middle names)
    to the canonical 'Driver Name' stored in master_drivers.xlsx.
    Falls back to the cleaned input string if no match is found.
    """
    clean_raw = re.sub(r"\s+", " ", str(raw_name)).strip() if pd.notna(raw_name) else ""
    if not clean_raw or clean_raw.lower() in ["nan", "none", "null", "unassigned"]:
        return clean_raw

    if (
        drivers_df is None
        or drivers_df.empty
        or "Driver Name" not in drivers_df.columns
    ):
        return clean_raw

    # 1. Match by Transporter ID first if provided
    clean_tid = str(transporter_id).strip().upper() if pd.notna(transporter_id) else ""
    if clean_tid and "Transporter ID" in drivers_df.columns:
        tid_match = drivers_df[
            drivers_df["Transporter ID"].astype(str).str.strip().str.upper() == clean_tid
        ]
        if not tid_match.empty:
            return str(tid_match.iloc[0]["Driver Name"]).strip()

    known_names = [
        str(n).strip()
        for n in drivers_df["Driver Name"].dropna().unique()
        if str(n).strip()
    ]

    # 2. Exact case-insensitive match
    raw_lower = clean_raw.lower()
    for kn in known_names:
        if kn.lower() == raw_lower:
            return kn

    # 3. Canonical first+last token match (strips middle names from Cortex)
    raw_norm = normalize_person_name(clean_raw)
    if raw_norm:
        for kn in known_names:
            if normalize_person_name(kn) == raw_norm:
                return kn

        # 4. Fuzzy similarity fallback
        best_name = None
        best_score = 0.0
        for kn in known_names:
            score = SequenceMatcher(None, raw_norm, normalize_person_name(kn)).ratio()
            if score >= threshold and score > best_score:
                best_score = score
                best_name = kn
        if best_name:
            return best_name

    return clean_raw


def process_fleet_data(vans_df):
    """Cleans and normalizes master_fleet.xlsx columns with standardized headers and UP/DOWN status values."""
    if vans_df is None or vans_df.empty:
        return pd.DataFrame()

    df = vans_df.copy()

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

    def clean_str(val):
        if pd.isna(val):
            return ""
        s = str(val).strip()
        if s.endswith(".0"):
            s = s[:-2]
        if s.upper() in ["NAN", "NONE", "NAT"]:
            return ""
        return s

    def clean_status(val):
        s = clean_str(val).upper()
        return "DOWN" if s == "DOWN" else "UP"

    out = pd.DataFrame()
    out["Van Bumper"] = df[bumper_col].apply(clean_str) if bumper_col else "UNNAMED"
    out["VIN"] = df[vin_col].apply(clean_str) if vin_col else out["Van Bumper"]
    out["Size Bracket"] = df[st_col].astype(str).str.strip().str.upper() if st_col else "M"
    out["Status"] = df[status_col].apply(clean_status) if status_col else "UP"
    out["Last Driven"] = df[driven_col].apply(clean_str) if driven_col else ""
    out["Remarks"] = df[remarks_col].apply(clean_str) if remarks_col else ""

    if "priority_rank" in df.columns:
        out["priority_rank"] = pd.to_numeric(df["priority_rank"], errors="coerce").fillna(10).astype(int)

    return out


def process_phone_data(phones_df):
    """Cleans and standardizes master_phones.xlsx data."""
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

    def clean_val(val):
        s = str(val).strip()
        if s.endswith(".0"):
            s = s[:-2]
        return s

    df["device_clean"] = df[device_col].apply(clean_val)
    df["number_clean"] = df[num_col].apply(clean_val)
    df["status_clean"] = df[status_col].astype(str).str.strip().str.upper() if status_col else "ACTIVE"

    return df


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

    return out


def find_matching_phone(bumper, phone_map):
    """Auto-pairs van bumper numbers to mobile devices."""
    if not phone_map:
        return "", ""

    b_str = str(bumper).strip()
    if b_str.endswith(".0"):
        b_str = b_str[:-2]

    if b_str in phone_map:
        return b_str, phone_map[b_str]

    b_no_zero = b_str.lstrip("0")
    if b_no_zero in phone_map:
        return b_no_zero, phone_map[b_no_zero]

    digits_only = "".join(filter(str.isdigit, b_str))
    if digits_only and digits_only in phone_map:
        return digits_only, phone_map[digits_only]

    digits_no_zero = digits_only.lstrip("0")
    if digits_no_zero and digits_no_zero in phone_map:
        return digits_no_zero, phone_map[digits_no_zero]

    return "", ""


def sync_live_roster_phones(roster_df, phones_df):
    """Re-syncs live roster Phone ID and Phone Number columns whenever the Master Phone Directory updates."""
    if roster_df is None or roster_df.empty or phones_df is None or phones_df.empty:
        return roster_df

    p_clean = process_phone_data(phones_df)
    active_p = (
        p_clean[~p_clean["status_clean"].isin(["INACTIVE", "RETIRED", "DELETED"])]
        if "status_clean" in p_clean.columns
        else p_clean
    )
    phone_map = dict(zip(active_p["device_clean"], active_p["number_clean"]))

    updated_roster = roster_df.copy()
    for idx, row in updated_roster.iterrows():
        bumper = str(row.get("Van Bumper", "")).strip()
        if bumper and bumper != "UNASSIGNED":
            pid, pnum = find_matching_phone(bumper, phone_map)
            updated_roster.at[idx, "Phone ID"] = pid
            updated_roster.at[idx, "Phone Number"] = pnum

    return updated_roster
