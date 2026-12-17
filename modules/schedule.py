import datetime
import io
import json
import math
import urllib.request
import pandas as pd
from engine import get_local_now
from modules.roster import _normalize_person_name, get_driver_bounce_back_history

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Table, TableStyle

    REPORTLAB_AVAILABLE = True
except ImportError:
    REPORTLAB_AVAILABLE = False

DAY_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
FRONT_HALF_INDICES = [0, 1, 2, 3]  # Sun, Mon, Tue, Wed
BACK_HALF_INDICES = [3, 4, 5, 6]  # Wed, Thu, Fri, Sat
WORK_SHIFTS = ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]
ROUTE_DRIVER_SHIFTS = ["Driver", "ORE"]


def normalize_standing_rules(standing_rules_dict):
    """
    Normalizes standing rules so each driver key maps to:
      {
        "display_name": str,
        "rules": [
          {
            "rule_id": str,
            "mode": "Fixed Days" | "Weekly Quota",
            "days": ["Sun", ...],
            "days_per_week": int,
            "shift": "Driver" | "ORE" | "ORE - Rider" | "Sweeper" | "Helper" | "OPS-AM" | "OPS-PM" | "On-Call" | "Cannot Work",
            "lock_only_fixed_days": bool,
          },
          ...
        ]
      }
    Fully backwards-compatible with legacy single-rule dicts.
    """
    if not standing_rules_dict or not isinstance(standing_rules_dict, dict):
        return {}

    normalized = {}
    for raw_key, val in standing_rules_dict.items():
        if not isinstance(val, dict):
            continue
        dn_key = str(raw_key).strip().lower()
        if not dn_key:
            continue

        disp_name = str(val.get("display_name", raw_key)).strip()
        raw_rules = val.get("rules")

        if isinstance(raw_rules, list):
            clean_rules = []
            for idx, r in enumerate(raw_rules):
                if not isinstance(r, dict):
                    continue
                shift = str(r.get("shift", "")).strip()
                if not shift:
                    continue
                mode = str(r.get("mode", "")).strip()
                days = [str(d).strip() for d in r.get("days", []) if str(d).strip() in DAY_ORDER]
                try:
                    dpw = int(r.get("days_per_week", 0))
                except Exception:
                    dpw = 0

                if not mode:
                    mode = "Fixed Days" if days else "Weekly Quota"

                if mode == "Fixed Days" and not days:
                    continue
                if mode == "Weekly Quota" and dpw <= 0:
                    continue

                clean_rules.append(
                    {
                        "rule_id": str(r.get("rule_id") or f"r_{idx}"),
                        "mode": mode,
                        "days": days if mode == "Fixed Days" else [],
                        "days_per_week": dpw if mode == "Weekly Quota" else len(days),
                        "shift": shift,
                        "lock_only_fixed_days": bool(r.get("lock_only_fixed_days", False)),
                    }
                )
            if clean_rules:
                normalized[dn_key] = {
                    "display_name": disp_name,
                    "rules": clean_rules,
                }
        else:
            # Legacy single-rule format migration
            days = [str(d).strip() for d in val.get("days", []) if str(d).strip() in DAY_ORDER]
            shift = str(val.get("shift", "")).strip()
            if days and shift:
                normalized[dn_key] = {
                    "display_name": disp_name,
                    "rules": [
                        {
                            "rule_id": "legacy_0",
                            "mode": "Fixed Days",
                            "days": days,
                            "days_per_week": len(days),
                            "shift": shift,
                            "lock_only_fixed_days": bool(val.get("lock_only_fixed_days", True)),
                        }
                    ],
                }

    return normalized


def get_driver_rule_constraints(standing_rules_dict, driver_name):
    """
    Returns aggregated constraints for a single driver:
      - blocked_days: set of day prefixes ('Sun'..'Sat') marked 'Cannot Work'
      - fixed_shifts: dict {day_prefix: shift_code} for Fixed Days rules
      - quota_rules: list of {'shift': str, 'days_per_week': int}
      - lock_only_fixed_days: bool
    """
    norm = normalize_standing_rules(standing_rules_dict)
    entry = norm.get(str(driver_name).strip().lower(), {})
    rules = entry.get("rules", [])

    blocked_days = set()
    fixed_shifts = {}
    quota_rules = []
    lock_only = False

    for r in rules:
        shift = r.get("shift", "")
        mode = r.get("mode", "Fixed Days")
        if shift == "Cannot Work":
            for d in r.get("days", []):
                blocked_days.add(d)
        elif mode == "Fixed Days":
            for d in r.get("days", []):
                fixed_shifts[d] = shift
            if r.get("lock_only_fixed_days", False):
                lock_only = True
        elif mode == "Weekly Quota":
            dpw = int(r.get("days_per_week", 0))
            if dpw > 0 and shift:
                quota_rules.append({"shift": shift, "days_per_week": dpw})

    return {
        "blocked_days": blocked_days,
        "fixed_shifts": fixed_shifts,
        "quota_rules": quota_rules,
        "lock_only_fixed_days": lock_only,
    }


def _find_day_column(columns, day_prefix):
    """Matches either 'Sun' or dated headers like 'Sun 15 Nov'."""
    prefix_lower = day_prefix.lower()
    if day_prefix in columns:
        return day_prefix
    return next(
        (c for c in columns if str(c).strip().lower().startswith(prefix_lower)),
        None,
    )


def apply_standing_schedules_to_df(
    schedule_df,
    day_headers,
    standing_rules_dict,
    overwrite_existing=False,
    expected_routes_dict=None,
):
    """
    Applies Fixed Days standing rules and 'Cannot Work' blackout days ('🚫 Off') to `schedule_df`.
    Never overwrites 'Rqst Off' (Long-Range PTO takes precedence) or manual overrides unless overwrite_existing=True.
    Skips Fixed Days standing rules on days where expected_routes_dict[dh] <= 0 (closed/holiday days).
    """
    if (
        schedule_df is None
        or schedule_df.empty
        or not standing_rules_dict
        or "Driver Name" not in schedule_df.columns
    ):
        return schedule_df

    norm_rules = normalize_standing_rules(standing_rules_dict)
    if not norm_rules:
        return schedule_df

    df = schedule_df.copy()
    day_prefix_to_header = {}
    for d_prefix in DAY_ORDER:
        matched = _find_day_column(day_headers, d_prefix)
        if matched:
            day_prefix_to_header[d_prefix] = matched

    closed_headers = set()
    if expected_routes_dict:
        for dh in day_headers:
            try:
                if int(expected_routes_dict.get(dh, 1)) <= 0:
                    closed_headers.add(dh)
            except Exception:
                pass

    for idx, row in df.iterrows():
        dn_lower = str(row.get("Driver Name", "")).strip().lower()
        if dn_lower not in norm_rules:
            continue

        constraints = get_driver_rule_constraints(norm_rules, dn_lower)
        blocked_days = constraints["blocked_days"]
        fixed_shifts = constraints["fixed_shifts"]

        # 1. Apply Fixed Working Days (skip any day marked Cannot Work or closed/0 routes)
        for d_prefix, fixed_shift in fixed_shifts.items():
            if d_prefix in blocked_days:
                continue
            dh = day_prefix_to_header.get(d_prefix)
            if not dh or dh not in df.columns or dh in closed_headers:
                continue
            curr_val = str(df.at[idx, dh]).strip()
            if curr_val == "Rqst Off":
                continue
            if overwrite_existing or curr_val in ["", "None", "nan", "NaN"]:
                df.at[idx, dh] = fixed_shift

        # 2. Enforce 'Cannot Work' blackout days as '🚫 Off' (unless already 'Rqst Off' or manually overridden)
        for d_prefix in blocked_days:
            dh = day_prefix_to_header.get(d_prefix)
            if not dh or dh not in df.columns:
                continue
            curr_val = str(df.at[idx, dh]).strip()
            if curr_val == "Rqst Off":
                continue
            if overwrite_existing or curr_val in ["", "None", "nan", "NaN", "Off", "🚫 Off"]:
                df.at[idx, dh] = "🚫 Off"

    return df


def send_discord_webhook(webhook_url, content_text):
    """Posts plain or markdown-formatted message strings directly to a Discord channel via Webhook."""
    if not webhook_url or not webhook_url.startswith("http"):
        return False, "Invalid or missing Discord Webhook URL."

    payload = {"content": content_text}
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Python-DSP-CommandCenter",
    }

    try:
        req = urllib.request.Request(
            webhook_url, data=data, headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            if response.status in [200, 204]:
                return True, "Successfully published announcement to Discord!"
            return False, f"Discord returned HTTP status {response.status}"
    except Exception as e:
        return False, f"Failed to post to Discord: {str(e)}"


def generate_discord_schedule(schedule_df, week_str="18-Oct to 24-Oct"):
    """
    Generates a tabular monospace Discord schedule announcement sorted alphabetically by First Name.
    Supports both Sun-Sat and dated column headers (e.g. 'Sun 15 Nov') and shift codes.
    """
    if schedule_df is None or schedule_df.empty:
        return "```\nNo weekly schedule available.\n```"

    df = schedule_df.copy()

    if "Last Name" not in df.columns or "First Name" not in df.columns:
        if "Driver Name" in df.columns:

            def split_name(val):
                parts = str(val).strip().split(" ", 1)
                if len(parts) == 2:
                    return parts[1], parts[0]  # Last, First
                return parts[0], ""

            df["Last Name"], df["First Name"] = zip(
                *df["Driver Name"].apply(split_name)
            )
        else:
            df["Last Name"] = "Driver"
            df["First Name"] = ""

    day_col_map = {}
    for d in DAY_ORDER:
        matched = _find_day_column(df.columns, d)
        if matched:
            day_col_map[d] = matched
        else:
            df[d] = ""
            day_col_map[d] = d

    def clean_shift(val):
        s = str(val).strip().upper()
        if s in ["DRIVER"]:
            return "Driver"
        elif s in ["ORE"]:
            return "ORE"
        elif s in ["ORE - RIDER", "ORE-RIDER", "RIDER"]:
            return "Rider"
        elif s in ["SWEEPER"]:
            return "Sweeper"
        elif s in ["HELPER"]:
            return "Helper"
        elif s in ["OPS-AM", "OPS-PM", "OPS", "OPS DISPATCH", "OPS CLOSEOUT"]:
            return "OPS"
        elif s in ["ON-CALL", "ON CALL", "STANDBY"]:
            return "OnCall"
        elif s in ["RQST OFF", "REQUEST OFF", "PTO", "RQSTOFF"]:
            return "RqstOff"
        return ""

    for d in DAY_ORDER:
        src_col = day_col_map[d]
        df[d] = df[src_col].apply(clean_shift)

    df = df.sort_values(
        by=["First Name", "Last Name"], ascending=[True, True]
    ).reset_index(drop=True)

    header_str = (
        f"{'Last Name':<12} | {'First Name':<10} | {'Sun':<7} | {'Mon':<7} |"
        f" {'Tue':<7} | {'Wed':<7} | {'Thu':<7} | {'Fri':<7} | {'Sat':<7}"
    )
    divider = "-" * len(header_str)

    lines = [
        f"**📅 WEEKLY DISPATCH SCHEDULE ({week_str.upper()})**",
        "```text",
        header_str,
        divider,
    ]

    for _, row in df.iterrows():
        last_n = str(row["Last Name"])[:12]
        first_n = str(row["First Name"])[:10]

        sun_v = str(row["Sun"])[:7]
        mon_v = str(row["Mon"])[:7]
        tue_v = str(row["Tue"])[:7]
        wed_v = str(row["Wed"])[:7]
        thu_v = str(row["Thu"])[:7]
        fri_v = str(row["Fri"])[:7]
        sat_v = str(row["Sat"])[:7]

        row_str = (
            f"{last_n:<12} | {first_n:<10} | {sun_v:<7} | {mon_v:<7} |"
            f" {tue_v:<7} | {wed_v:<7} | {thu_v:<7} | {fri_v:<7} | {sat_v:<7}"
        )
        lines.append(row_str)

    lines.append("```")
    return "\n".join(lines)


def generate_schedule_pdf(
    schedule_df: pd.DataFrame,
    day_dates: list,
    day_headers: list,
    week_num: int = None,
    revision_label: str = None,
    rows_per_page: int = 18,
) -> bytes:
    """
    Generates a clean, paginated Landscape Letter PDF matching the JNA Logistics
    Weekly Schedule Assignments sheet format.
    """
    if not REPORTLAB_AVAILABLE:
        raise ImportError(
            "The 'reportlab' package is required for PDF export. Add 'reportlab' to requirements.txt."
        )

    buffer = io.BytesIO()
    page_w, page_h = landscape(letter)  # 792 x 612 pt
    c = canvas.Canvas(buffer, pagesize=(page_w, page_h))

    margin_x = 34
    usable_w = page_w - (2 * margin_x)

    if schedule_df is None or schedule_df.empty:
        df = pd.DataFrame(columns=["Driver Name"] + day_headers)
    else:
        df = schedule_df.copy()
        df = df.sort_values(
            by="Driver Name",
            key=lambda s: s.fillna("").astype(str).str.strip().str.lower(),
            ascending=True,
        ).reset_index(drop=True)

    col_map = {}
    for i, d_prefix in enumerate(DAY_ORDER):
        if i < len(day_headers) and day_headers[i] in df.columns:
            col_map[d_prefix] = day_headers[i]
        else:
            matched = _find_day_column(df.columns, d_prefix)
            col_map[d_prefix] = matched

    def format_pdf_cell(val):
        s = str(val).strip() if pd.notna(val) else ""
        u = s.upper()
        if u in ["", "NAN", "NONE", "OFF", "🚫 OFF", "RQST OFF", "REQUEST OFF", "PTO", "RQSTOFF"]:
            return ""
        if u in ["OPS-AM", "OPS-PM", "OPS", "OPS DISPATCH", "OPS CLOSEOUT"]:
            return "OPS"
        if u in ["DRIVER"]:
            return "Driver"
        if u in ["ORE"]:
            return "ORE"
        if u in ["ORE - RIDER", "ORE-RIDER"]:
            return "ORE-Rider"
        if u in ["SWEEPER"]:
            return "Sweeper"
        if u in ["HELPER"]:
            return "Helper"
        if u in ["ON-CALL", "ON CALL", "STANDBY"]:
            return "On-Call"
        return s

    formatted_rows = []
    for _, row in df.iterrows():
        member_name = str(row.get("Driver Name", "")).strip()
        if not member_name:
            continue
        day_cells = []
        active_days = 0
        for d_prefix in DAY_ORDER:
            src_col = col_map.get(d_prefix)
            cell_txt = format_pdf_cell(row.get(src_col, "")) if src_col else ""
            if cell_txt != "" and cell_txt != "On-Call":
                active_days += 1
            day_cells.append(cell_txt)
        formatted_rows.append([member_name] + day_cells + [str(active_days)])

    if not formatted_rows:
        formatted_rows = [["No scheduled team members", "", "", "", "", "", "", "", "0"]]

    local_today = get_local_now().date()
    if day_dates and len(day_dates) >= 7:
        start_dt = day_dates[0]
        end_dt = day_dates[6]
        date_range_str = f"{start_dt.strftime('%b %d, %Y')} - {end_dt.strftime('%b %d, %Y')}"
        week_start_iso = start_dt.strftime("%Y-%m-%d")
        col_headers = ["Team member"] + [
            f"{d.strftime('%a')}\n{d.strftime('%m-%d')}" for d in day_dates[:7]
        ] + ["Days"]
    else:
        date_range_str = local_today.strftime("%b %d, %Y")
        week_start_iso = local_today.strftime("%Y-%m-%d")
        col_headers = ["Team member"] + DAY_ORDER + ["Days"]

    generated_str = local_today.strftime("%m/%d/%Y")
    rev_text = (
        revision_label
        if revision_label
        else (f"Week {int(week_num):02d}" if week_num is not None else "Active Schedule")
    )

    total_pages = max(1, math.ceil(len(formatted_rows) / rows_per_page))
    col_widths = [180] + [72] * 7 + [40]

    for page_idx in range(total_pages):
        chunk = formatted_rows[
            page_idx * rows_per_page : (page_idx + 1) * rows_per_page
        ]

        badge_x = margin_x
        badge_y = page_h - 68
        badge_w = 54
        badge_h = 34
        c.setFillColor(colors.HexColor("#13294B"))
        c.roundRect(badge_x, badge_y, badge_w, badge_h, 3, stroke=0, fill=1)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 11)
        c.drawCentredString(badge_x + badge_w / 2, badge_y + 18, "JNA")
        c.setFont("Helvetica-Bold", 5.5)
        c.drawCentredString(badge_x + badge_w / 2, badge_y + 8, "LOGISTICS, INC")

        text_x = badge_x + badge_w + 10
        c.setFillColor(colors.HexColor("#1F2937"))
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(text_x, page_h - 44, "JNA LOGISTICS, INC.")
        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica-Bold", 15)
        c.drawString(text_x, page_h - 60, "Weekly schedule")
        c.setFillColor(colors.HexColor("#374151"))
        c.setFont("Helvetica", 9.5)
        c.drawString(text_x, page_h - 73, date_range_str)
        c.setFillColor(colors.HexColor("#6B7280"))
        c.setFont("Helvetica-Bold", 7.5)
        c.drawString(
            text_x, page_h - 85, "SCHEDULE ASSIGNMENTS | Weekly notes excluded"
        )

        box_w = 138
        box_h = 46
        box_x = page_w - margin_x - box_w
        box_y = page_h - 82
        c.setFillColor(colors.HexColor("#F9FAFB"))
        c.setStrokeColor(colors.HexColor("#D1D5DB"))
        c.setLineWidth(0.8)
        c.roundRect(box_x, box_y, box_w, box_h, 4, stroke=1, fill=1)

        c.setFillColor(colors.HexColor("#374151"))
        c.setFont("Helvetica-Bold", 7.5)
        c.drawRightString(box_x + box_w - 8, box_y + 33, "SAVED SCHEDULE")
        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica-Bold", 9.5)
        c.drawRightString(box_x + box_w - 8, box_y + 20, rev_text)
        c.setFillColor(colors.HexColor("#6B7280"))
        c.setFont("Helvetica", 8)
        c.drawRightString(
            box_x + box_w - 8, box_y + 8, f"Generated {generated_str}"
        )

        header_line_y = page_h - 94
        c.setStrokeColor(colors.HexColor("#E5E7EB"))
        c.setLineWidth(0.8)
        c.line(margin_x, header_line_y, page_w - margin_x, header_line_y)

        table_data = [col_headers] + chunk
        row_heights = [26] + [23] * len(chunk)

        tbl = Table(table_data, colWidths=col_widths, rowHeights=row_heights)
        tbl_style = TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F3F4F6")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#111827")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 8.5),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
                ("FONTNAME", (1, 1), (-2, -1), "Helvetica"),
                ("FONTNAME", (-1, 1), (-1, -1), "Helvetica-Bold"),
                ("FONTSIZE", (0, 1), (-1, -1), 8.5),
                ("TEXTCOLOR", (0, 1), (-1, -1), colors.HexColor("#1F2937")),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
                ("LINEABOVE", (0, 0), (-1, 0), 1.0, colors.HexColor("#9CA3AF")),
                ("LINEBELOW", (0, 0), (-1, 0), 1.0, colors.HexColor("#9CA3AF")),
            ]
        )

        for r_idx in range(1, len(table_data)):
            if r_idx % 2 == 0:
                tbl_style.add(
                    "BACKGROUND", (0, r_idx), (-1, r_idx), colors.HexColor("#FAFAFA")
                )
            for c_idx in range(1, 8):
                val = table_data[r_idx][c_idx]
                if val == "OPS":
                    tbl_style.add(
                        "BACKGROUND",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#EEF2FF"),
                    )
                    tbl_style.add(
                        "TEXTCOLOR",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#1E3A8A"),
                    )
                    tbl_style.add(
                        "FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold"
                    )
                elif val in ["ORE", "ORE-Rider"]:
                    tbl_style.add(
                        "BACKGROUND",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#F3E8FF"),
                    )
                    tbl_style.add(
                        "TEXTCOLOR",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#6B21A8"),
                    )
                    tbl_style.add(
                        "FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold"
                    )
                elif val == "Sweeper":
                    tbl_style.add(
                        "BACKGROUND",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#FEF3C7"),
                    )
                    tbl_style.add(
                        "TEXTCOLOR",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#92400E"),
                    )
                    tbl_style.add(
                        "FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold"
                    )
                elif val == "Helper":
                    tbl_style.add(
                        "BACKGROUND",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#ECFDF5"),
                    )
                    tbl_style.add(
                        "TEXTCOLOR",
                        (c_idx, r_idx),
                        (c_idx, r_idx),
                        colors.HexColor("#065F46"),
                    )

        tbl.setStyle(tbl_style)
        _, tbl_h = tbl.wrapOn(c, usable_w, page_h)
        tbl_y = header_line_y - 10 - tbl_h
        tbl.drawOn(c, margin_x, tbl_y)

        footer_line_y = 42
        c.setStrokeColor(colors.HexColor("#E5E7EB"))
        c.setLineWidth(0.7)
        c.line(margin_x, footer_line_y, page_w - margin_x, footer_line_y)

        c.setFillColor(colors.HexColor("#6B7280"))
        c.setFont("Helvetica", 7.5)
        c.drawString(
            margin_x,
            29,
            "Days excludes blank, Off, On-Call, PTO and Requested off. Blank means unassigned.",
        )
        c.drawString(margin_x, 18, f"JNA Logistics | {week_start_iso}")
        c.drawRightString(
            page_w - margin_x, 18, f"Page {page_idx + 1} of {total_pages}"
        )

        if page_idx < total_pages - 1:
            c.showPage()

    c.save()
    buffer.seek(0)
    return buffer.getvalue()


def generate_discord_top_drivers(
    top_drivers_df, week_str="2026-W41", min_pkg_threshold=100
):
    """
    Generates Discord Top Driver Announcements filtering out nursery / ultra-low volume routes 
    to ensure bonus recognition goes to full-volume DAs.
    """
    if top_drivers_df is None or top_drivers_df.empty:
        return "No scorecard metrics available."

    md = f"🏆 **TOP DRIVER RECOGNITION - WEEK {week_str.upper()}** 🏆\n"
    md += (
        "Congratulations to our top performing Delivery Associates of the week!"
        " Thank you for your dedication to safety and delivery excellence!\n\n"
    )

    medals = [
        "🥇 **1ST PLACE**",
        "🥈 **2ND PLACE**",
        "🥉 **3RD PLACE**",
        "⭐ **TOP PERFORMER**",
        "⭐ **TOP PERFORMER**",
    ]

    score_col = (
        "Unified_Composite_Score"
        if "Unified_Composite_Score" in top_drivers_df.columns
        else "Overall Score"
    )

    filtered_df = (
        top_drivers_df[
            top_drivers_df["Packages Delivered"] >= min_pkg_threshold
        ].copy()
        if "Packages Delivered" in top_drivers_df.columns
        else top_drivers_df.copy()
    )
    sorted_top = filtered_df.sort_values(
        by=[score_col, "Packages Delivered"], ascending=[False, False]
    ).reset_index(drop=True)

    for idx, row in sorted_top.head(5).iterrows():
        medal = medals[idx] if idx < len(medals) else "⭐ **TOP PERFORMER**"
        d_name = row["Driver Name"]
        score = row[score_col]
        standing = row.get("Overall Standing", "Platinum")
        fico = row.get("FICO", "850")
        pkgs = row.get("Packages Delivered", "0")

        md += f"{medal}: **{d_name}**\n"
        md += (
            f"   • DQI Score: `{score}` | Standing: `{standing}` | FICO: `{fico}`"
            f" | Packages: `{pkgs}`\n\n"
        )

    md += "Keep up the fantastic work team! 🚛💨"
    return md


def _get_trailing_work_streak(driver_name_lower, prev_week_df, work_shifts):
    """Counts consecutive work shifts at the end of the previous week (ending Saturday)."""
    if (
        prev_week_df is None
        or prev_week_df.empty
        or "Driver Name" not in prev_week_df.columns
    ):
        return 0

    match = prev_week_df[
        prev_week_df["Driver Name"].astype(str).str.strip().str.lower()
        == driver_name_lower
    ]
    if match.empty:
        return 0

    row = match.iloc[0]
    streak = 0
    for d in reversed(DAY_ORDER):
        col = _find_day_column(prev_week_df.columns, d)
        if not col:
            break
        val = str(row.get(col, "")).strip()
        if val in work_shifts:
            streak += 1
        else:
            break
    return streak


def _get_prior_week_worked_days(driver_name_lower, prev_week_df, work_shifts):
    """Returns a set of day prefixes ('Sun'..'Sat') the driver worked in the previous week."""
    if (
        prev_week_df is None
        or prev_week_df.empty
        or "Driver Name" not in prev_week_df.columns
    ):
        return set()

    match = prev_week_df[
        prev_week_df["Driver Name"].astype(str).str.strip().str.lower()
        == driver_name_lower
    ]
    if match.empty:
        return set()

    row = match.iloc[0]
    worked_prefixes = set()
    for d in DAY_ORDER:
        col = _find_day_column(prev_week_df.columns, d)
        if not col:
            continue
        val = str(row.get(col, "")).strip()
        if val in work_shifts:
            worked_prefixes.add(d)
    return worked_prefixes


def _would_exceed_consecutive_limit(
    row,
    day_headers,
    candidate_idx,
    work_shifts,
    trailing_prev_streak=0,
    max_consecutive=5,
):
    """Checks if scheduling candidate_idx would create more than max_consecutive straight work days."""
    worked = [str(row.get(dh, "")).strip() in work_shifts for dh in day_headers]
    worked[candidate_idx] = True

    streak = trailing_prev_streak
    for is_working in worked:
        if is_working:
            streak += 1
            if streak > max_consecutive:
                return True
        else:
            streak = 0
    return False


def _compute_attendance_penalty_map(attendance_log_df=None):
    """Computes trailing 30-day attendance penalty points per driver (lowercase)."""
    if attendance_log_df is None:
        try:
            from engine import load_local_attendance_log
            attendance_log_df = load_local_attendance_log()
        except Exception:
            attendance_log_df = pd.DataFrame()

    penalties = {}
    if attendance_log_df is None or attendance_log_df.empty or "Driver Name" not in attendance_log_df.columns:
        return penalties

    cutoff = get_local_now().date() - datetime.timedelta(days=30)
    for _, row in attendance_log_df.iterrows():
        dn = str(row.get("Driver Name", "")).strip().lower()
        if not dn:
            continue
        try:
            if pd.to_datetime(row.get("Date")).date() < cutoff:
                continue
        except Exception:
            pass

        inf = str(row.get("Infraction Type", "")).upper()
        if "NCNS" in inf or "NO-CALL" in inf or "NO-SHOW" in inf:
            pts = 15.0
        elif "CALL-OUT" in inf or "CALL OUT" in inf or "CALLOUT" in inf:
            pts = 6.0
        elif "LATE" in inf:
            pts = 2.0
        else:
            pts = 0.0
        penalties[dn] = penalties.get(dn, 0.0) + pts

    return penalties


def _ordered_candidate_day_indices(
    df,
    day_headers,
    buffered_targets,
    route_driver_shifts,
    driver_pref,
    allow_overflow,
    prior_worked_prefixes=None,
):
    """
    Returns day indices ordered by:
      1. Prior-week schedule continuity (days worked last week evaluated first for predictability)
      2. Driver shift preference ('Front' Sun-Wed vs 'Back' Wed-Sat vs 'Any')
      3. Remaining daily route-driver buffer capacity (counting only Driver + ORE)
    """
    prior_worked_prefixes = prior_worked_prefixes or set()

    def _day_sort_key(i):
        dh = day_headers[i]
        d_prefix = dh.split()[0]
        is_prior_day = 1 if d_prefix in prior_worked_prefixes else 0
        rem_cap = buffered_targets[dh] - len(df[df[dh].isin(route_driver_shifts)])
        if "Front" in driver_pref:
            is_pref_half = 1 if i in FRONT_HALF_INDICES else 0
        elif "Back" in driver_pref:
            is_pref_half = 1 if i in BACK_HALF_INDICES else 0
        else:
            is_pref_half = 1
        return (is_prior_day, is_pref_half, rem_cap)

    if "Front" in driver_pref:
        base_indices = list(FRONT_HALF_INDICES) + (
            [i for i in range(len(day_headers)) if i not in FRONT_HALF_INDICES]
            if allow_overflow
            else []
        )
    elif "Back" in driver_pref:
        base_indices = list(BACK_HALF_INDICES) + (
            [i for i in range(len(day_headers)) if i not in BACK_HALF_INDICES]
            if allow_overflow
            else []
        )
    else:
        base_indices = list(range(len(day_headers)))

    return sorted(base_indices, key=_day_sort_key, reverse=True)


def auto_generate_pattern_weekly_schedule(
    schedule_df,
    day_headers,
    expected_routes_dict,
    drivers_df=None,
    target_shifts_per_driver=4,
    min_shifts_per_driver=2,
    prev_week_schedule_df=None,
    max_consecutive_days=5,
    clear_existing_non_pto=False,
    standing_rules_dict=None,
    attendance_log_df=None,
):
    """
    Demand-balanced auto-scheduler supporting multiple standing rules per driver and prior-week continuity:
    - Step 0: Applies Fixed Days standing rules (skipping 0-route days) and enforces 'Cannot Work' blackout days ('🚫 Off').
    - Step 0b: Fulfills Weekly Quota standing rules (e.g., 2 days OPS-AM + 2 days Driver)
      prioritizing prior-week worked days while respecting 'Cannot Work' days, 'Rqst Off', and max consecutive days.
    - Pass 1: Ensures every remaining unlocked driver receives at least `min_shifts_per_driver`
      (2 shifts/week) in reliability-adjusted scorecard-rank order (with Option 1 bounce-back boost),
      matching their prior-week workdays whenever capacity allows.
    - Pass 2: Tops up unlocked drivers up to `target_shifts_per_driver` (4 shifts/week)
      within daily +20% overstrength targets (counting only Driver + ORE), matching prior-week workdays first.
    """
    if schedule_df is None or schedule_df.empty:
        return schedule_df

    df = schedule_df.copy()
    work_shifts = list(WORK_SHIFTS)
    route_driver_shifts = list(ROUTE_DRIVER_SHIFTS)
    protected_statuses = ["Rqst Off", "Off", "🚫 Off", "On-Call"]

    norm_rules = normalize_standing_rules(standing_rules_dict)

    if clear_existing_non_pto:
        for idx, row in df.iterrows():
            for dh in day_headers:
                val = str(row.get(dh, "")).strip()
                if val not in protected_statuses:
                    df.at[idx, dh] = ""

    # Step 0: Apply Fixed Days standing rules and Cannot Work blackout days (skipping closed days)
    if norm_rules:
        df = apply_standing_schedules_to_df(
            df,
            day_headers,
            norm_rules,
            overwrite_existing=clear_existing_non_pto,
            expected_routes_dict=expected_routes_dict,
        )

    pref_map = {}
    score_map = {}
    role_map = {}
    att_penalties = _compute_attendance_penalty_map(attendance_log_df)

    # Option 1 Bounce-Back History based on who actually drove solo routes
    ref_start_date = None
    if day_headers:
        try:
            ref_start_date = pd.to_datetime(day_headers[0], format="%a %d %b", errors="coerce").date()
        except Exception:
            ref_start_date = None
    bounce_history = get_driver_bounce_back_history(
        target_date=ref_start_date if ref_start_date else get_local_now().date(),
        attendance_log_df=attendance_log_df,
    )

    if (
        drivers_df is not None
        and not drivers_df.empty
        and "Driver Name" in drivers_df.columns
    ):
        p_col = next(
            (
                c
                for c in drivers_df.columns
                if "pref" in c.lower()
                or "shift" in c.lower()
                or "pattern" in c.lower()
            ),
            None,
        )
        s_col = next(
            (
                c
                for c in drivers_df.columns
                if "score" in c.lower() or "rank" in c.lower()
            ),
            None,
        )
        r_col = next((c for c in drivers_df.columns if "role" in c.lower()), None)

        for _, r in drivers_df.iterrows():
            d_name = str(r.get("Driver Name", "")).strip().lower()
            norm_dn = _normalize_person_name(d_name)
            b_info = bounce_history.get(norm_dn, {})
            b_boost = float(b_info.get("boost_points", 0.0)) + (1000.0 if b_info.get("is_protected") else 0.0)

            if p_col:
                pref_map[d_name] = str(r.get(p_col, "Any")).strip()
            if r_col:
                role_map[d_name] = str(r.get(r_col, "Driver Associate")).strip()
            if s_col:
                try:
                    base_sc = float(r.get(s_col, 100.0))
                except Exception:
                    base_sc = 100.0
                score_map[d_name] = base_sc - att_penalties.get(d_name, 0.0) + b_boost

    def _row_priority_score(raw_name):
        dn = str(raw_name).strip().lower()
        if dn in score_map:
            return score_map[dn]
        norm_dn = _normalize_person_name(dn)
        b_info = bounce_history.get(norm_dn, {})
        b_boost = float(b_info.get("boost_points", 0.0)) + (1000.0 if b_info.get("is_protected") else 0.0)
        return 100.0 - att_penalties.get(dn, 0.0) + b_boost

    df["__temp_score"] = df["Driver Name"].map(_row_priority_score)
    df = df.sort_values(by="__temp_score", ascending=False).reset_index(drop=True)

    # Roster 20% overstrength in Drivers/ORE only (OPS/Riders/Sweepers/Helpers don't eat route slots)
    buffered_targets = {
        dh: (
            int(math.ceil(expected_routes_dict.get(dh, 0) * 1.20))
            if expected_routes_dict.get(dh, 0) > 0
            else 0
        )
        for dh in day_headers
    }

    trailing_streaks = {
        idx: _get_trailing_work_streak(
            str(row.get("Driver Name", "")).strip().lower(),
            prev_week_schedule_df,
            work_shifts,
        )
        for idx, row in df.iterrows()
    }

    prior_worked_map = {
        idx: _get_prior_week_worked_days(
            str(row.get("Driver Name", "")).strip().lower(),
            prev_week_schedule_df,
            work_shifts,
        )
        for idx, row in df.iterrows()
    }

    # Step 0b: Fulfill Weekly Quota Standing Rules (e.g. 2 days OPS-AM + 2 days Driver)
    for idx, row in df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip().lower()
        constraints = get_driver_rule_constraints(norm_rules, d_name)
        quota_rules = constraints["quota_rules"]
        if not quota_rules:
            continue

        blocked_days = constraints["blocked_days"]
        driver_pref = pref_map.get(d_name, "Any").title()
        trailing_streak = trailing_streaks[idx]
        prior_worked = prior_worked_map[idx]

        # Prioritize non-Driver quotas (like OPS-AM/OPS-PM) first, then Driver/ORE quotas
        sorted_quotas = sorted(
            quota_rules,
            key=lambda q: 0 if q["shift"] not in ["Driver", "ORE"] else 1,
        )

        for q_rule in sorted_quotas:
            target_shift = q_rule["shift"]
            needed_count = int(q_rule["days_per_week"])

            already_assigned = sum(
                1
                for dh in day_headers
                if str(df.at[idx, dh]).strip() == target_shift
            )
            remaining = needed_count - already_assigned
            if remaining <= 0:
                continue

            candidate_indices = _ordered_candidate_day_indices(
                df,
                day_headers,
                buffered_targets,
                route_driver_shifts,
                driver_pref,
                allow_overflow=True,
                prior_worked_prefixes=prior_worked,
            )

            for day_idx in candidate_indices:
                if remaining <= 0:
                    break
                dh = day_headers[day_idx]
                day_prefix = dh.split()[0]
                if day_prefix in blocked_days:
                    continue

                existing_val = str(df.at[idx, dh]).strip()
                if existing_val != "" and existing_val.lower() not in ["none", "nan"]:
                    continue

                # Skip closed/0-route days
                if buffered_targets[dh] <= 0:
                    continue

                if _would_exceed_consecutive_limit(
                    df.loc[idx],
                    day_headers,
                    day_idx,
                    work_shifts,
                    trailing_prev_streak=trailing_streak,
                    max_consecutive=max_consecutive_days,
                ):
                    continue

                df.at[idx, dh] = target_shift
                remaining -= 1

    # Determine which drivers have standing rules that cap/lock their weekly schedule
    strictly_locked_drivers = set()
    for dn_key in norm_rules:
        c_info = get_driver_rule_constraints(norm_rules, dn_key)
        if c_info["lock_only_fixed_days"] or len(c_info["quota_rules"]) > 0:
            strictly_locked_drivers.add(dn_key)

    def _assign_shifts_up_to_cap(shift_cap, allow_overflow_for_minimum=False):
        for idx, row in df.iterrows():
            d_name = str(row.get("Driver Name", "")).strip().lower()

            if d_name in strictly_locked_drivers:
                continue

            constraints = get_driver_rule_constraints(norm_rules, d_name)
            blocked_days = constraints["blocked_days"]

            current_shifts = sum(
                1
                for dh in day_headers
                if str(df.at[idx, dh]).strip() in work_shifts
            )
            if current_shifts >= shift_cap:
                continue

            driver_pref = pref_map.get(d_name, "Any").title()
            driver_role = role_map.get(d_name, "Driver Associate").lower()
            trailing_streak = trailing_streaks[idx]
            prior_worked = prior_worked_map[idx]

            candidate_indices = _ordered_candidate_day_indices(
                df,
                day_headers,
                buffered_targets,
                route_driver_shifts,
                driver_pref,
                allow_overflow=allow_overflow_for_minimum,
                prior_worked_prefixes=prior_worked,
            )

            for day_idx in candidate_indices:
                if current_shifts >= shift_cap:
                    break

                dh = day_headers[day_idx]
                day_prefix = dh.split()[0]
                if day_prefix in blocked_days:
                    continue

                existing_val = str(df.at[idx, dh]).strip()
                if existing_val != "" and existing_val.lower() not in ["none", "nan"]:
                    continue

                buf_target = buffered_targets[dh]
                if buf_target <= 0:
                    continue

                # Only count route-carrying shifts (Driver + ORE) toward the 20% overstrength cap
                day_current_drivers = len(df[df[dh].isin(route_driver_shifts)])
                if day_current_drivers >= buf_target:
                    continue

                if _would_exceed_consecutive_limit(
                    df.loc[idx],
                    day_headers,
                    day_idx,
                    work_shifts,
                    trailing_prev_streak=trailing_streak,
                    max_consecutive=max_consecutive_days,
                ):
                    continue

                if "operations manager" in driver_role or "dispatcher" in driver_role:
                    am_count = len(df[df[dh] == "OPS-AM"])
                    pm_count = len(df[df[dh] == "OPS-PM"])
                    shift_label = "OPS-AM" if am_count <= pm_count else "OPS-PM"
                else:
                    # Weekly auto-scheduler only rosters Drivers; Sweepers/Helpers are assigned at 17:30
                    shift_label = "Driver"

                df.at[idx, dh] = shift_label
                current_shifts += 1

    # Pass 1: Guarantee minimum 2 shifts/week across all non-locked drivers in priority order
    _assign_shifts_up_to_cap(
        min_shifts_per_driver, allow_overflow_for_minimum=True
    )

    # Pass 2: Top up highest-priority drivers up to full 4 shifts/week
    _assign_shifts_up_to_cap(
        target_shifts_per_driver, allow_overflow_for_minimum=False
    )

    df = df.drop(columns=["__temp_score"], errors="ignore")
    sort_cols = [
        c
        for c in ["First Name", "Last Name", "Driver Name"]
        if c in df.columns
    ]
    if sort_cols:
        df = df.sort_values(by=sort_cols, ascending=True).reset_index(drop=True)

    return df


def calculate_driver_attendance_metrics(schedule_df, attendance_log_df):
    """
    Cross-references scheduled shift counts against logged infractions in attendance_log.xlsx.
    Supports both Sun-Sat and dated headers ('Sun 15 Nov', etc.).
    """
    if schedule_df is None or schedule_df.empty:
        return pd.DataFrame(
            columns=[
                "Driver Name",
                "Scheduled Shifts",
                "Late Starts",
                "Call-Outs",
                "No-Shows",
                "Incomplete Shifts",
                "Total Infractions",
                "Reliability Rating",
            ]
        )

    records = []
    infractions_by_driver = {}
    if attendance_log_df is not None and not attendance_log_df.empty:
        for _, row in attendance_log_df.iterrows():
            d = str(row.get("Driver Name", "")).strip()
            itype = str(row.get("Infraction Type", "")).strip().upper()
            if d:
                if d not in infractions_by_driver:
                    infractions_by_driver[d] = {
                        "LATE": 0,
                        "CALLOUT": 0,
                        "NOSHOW": 0,
                        "INCOMPLETE": 0,
                    }

                if "LATE" in itype:
                    infractions_by_driver[d]["LATE"] += 1
                elif "CALL-OUT" in itype or "CALLOUT" in itype or "CALL OUT" in itype:
                    infractions_by_driver[d]["CALLOUT"] += 1
                elif "NO-SHOW" in itype or "NOSHOW" in itype or "NCNS" in itype or "NO-CALL" in itype:
                    infractions_by_driver[d]["NOSHOW"] += 1
                elif "INCOMPLETE" in itype or "LEFT EARLY" in itype:
                    infractions_by_driver[d]["INCOMPLETE"] += 1

    day_cols = [
        c for d in DAY_ORDER if (c := _find_day_column(schedule_df.columns, d))
    ]

    for _, row in schedule_df.iterrows():
        d_name = str(row.get("Driver Name", "")).strip()
        if not d_name:
            continue

        scheduled_cnt = 0
        for col in day_cols:
            shift_val = str(row.get(col, "")).strip().upper()
            if shift_val in [
                "DRIVER",
                "ORE",
                "ORE - RIDER",
                "SWEEPER",
                "HELPER",
                "OPS-AM",
                "OPS-PM",
                "OPS",
                "ON-CALL",
                "STANDBY",
            ]:
                scheduled_cnt += 1

        d_counts = infractions_by_driver.get(
            d_name, {"LATE": 0, "CALLOUT": 0, "NOSHOW": 0, "INCOMPLETE": 0}
        )
        total_inf = (
            d_counts["LATE"]
            + d_counts["CALLOUT"]
            + d_counts["NOSHOW"]
            + d_counts["INCOMPLETE"]
        )

        if total_inf == 0:
            rating = "⭐⭐⭐⭐⭐ Excellent"
        elif total_inf <= 2:
            rating = "⭐⭐⭐⭐ Good"
        elif total_inf <= 4:
            rating = "⚠️ Needs Improvement"
        else:
            rating = "🚨 Critical Action Required"

        records.append(
            {
                "Driver Name": d_name,
                "Scheduled Shifts": scheduled_cnt,
                "Late Starts": d_counts["LATE"],
                "Call-Outs": d_counts["CALLOUT"],
                "No-Shows": d_counts["NOSHOW"],
                "Incomplete Shifts": d_counts["INCOMPLETE"],
                "Total Infractions": total_inf,
                "Reliability Rating": rating,
            }
        )

    return (
        pd.DataFrame(records)
        .sort_values(
            by=["Total Infractions", "Driver Name"], ascending=[False, True]
        )
        .reset_index(drop=True)
    )
