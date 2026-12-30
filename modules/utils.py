import base64
from difflib import SequenceMatcher
from pathlib import Path
import re
import pandas as pd


def get_jnal_logo_path() -> str | None:
    """Finds 'JNAL Logo.png' in the repo root or assets/ folder."""
    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "JNAL Logo.png",
        here.parent / "assets" / "JNAL Logo.png",
        Path("JNAL Logo.png"),
        Path("assets") / "JNAL Logo.png",
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return str(p)
    return None


def get_jnal_logo_base64() -> str:
    """Returns a base64 data URI for embedding 'JNAL Logo.png' into printable HTML."""
    logo_path = get_jnal_logo_path()
    if not logo_path:
        return ""
    try:
        raw = Path(logo_path).read_bytes()
        encoded = base64.b64encode(raw).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except Exception:
        return ""


def normalize_name(name_str) -> str:
    """Normalizes 'Last, First' or 'First Middle Last' to 'first last' lowercase."""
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


def is_driver_in_directory(
    cortex_name: str, known_drivers_list: list, similarity_threshold: float = 0.85
) -> bool:
    cortex_norm = normalize_name(cortex_name)
    if not cortex_norm:
        return True
    for known in known_drivers_list:
        known_norm = normalize_name(known)
        if cortex_norm == known_norm:
            return True
        if SequenceMatcher(None, cortex_norm, known_norm).ratio() >= similarity_threshold:
            return True
    return False


def get_prioritized_driver_dropdown(
    drivers_df: pd.DataFrame,
    current_roster: pd.DataFrame = None,
    active_only: bool = True,
):
    """
    Returns (options, label_to_name) with today's on-road drivers/helpers pinned
    at the top with a green badge, followed by the rest of the directory.
    """
    on_road = []
    if current_roster is not None and not current_roster.empty:
        for col in ["Driver", "Helper"]:
            if col in current_roster.columns:
                for val in current_roster[col].dropna().unique():
                    v = str(val).strip()
                    if v and v.lower() not in ["nan", "none", "null", "unassigned"] and v not in on_road:
                        on_road.append(v)

    all_drivers = []
    if drivers_df is not None and not drivers_df.empty and "Driver Name" in drivers_df.columns:
        src = drivers_df
        if active_only and "Status" in src.columns:
            src = src[src["Status"].astype(str).str.upper() != "INACTIVE"]
        all_drivers = sorted(src["Driver Name"].dropna().astype(str).str.strip().unique().tolist())

    options = []
    label_to_name = {}
    seen = set()

    for name in sorted(on_road):
        lbl = f"🟢 {name} (On Road Today)"
        options.append(lbl)
        label_to_name[lbl] = name
        seen.add(name.lower())

    for name in all_drivers:
        if name and name.lower() not in seen:
            options.append(name)
            label_to_name[name] = name
            seen.add(name.lower())

    return options, label_to_name


def get_fleet_van_options(fleet_df: pd.DataFrame) -> list:
    """Returns ['N/A', ...sorted van bumpers...] regardless of raw column header."""
    vans = ["N/A"]
    if fleet_df is not None and not fleet_df.empty:
        bumper_col = next(
            (
                c
                for c in fleet_df.columns
                if str(c).strip().lower() in ["van bumper", "vehiclename", "bumper", "bumper #"]
            ),
            None,
        )
        if bumper_col:
            raw_vans = (
                fleet_df[bumper_col]
                .dropna()
                .astype(str)
                .str.strip()
                .str.replace(r"\.0$", "", regex=True)
                .unique()
                .tolist()
            )
            vans.extend(sorted([v for v in raw_vans if v and v.upper() != "UNNAMED"]))
    return vans
