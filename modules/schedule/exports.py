import io
import json
import math
import urllib.request
import pandas as pd
from engine import get_local_now

from .common import DAY_ORDER, _find_day_column

try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Table, TableStyle

    REPORTLAB_AVAILABLE = True
except ImportError:
    REPORTLAB_AVAILABLE = False


def send_discord_webhook(webhook_url, content_text):
    if not webhook_url or not webhook_url.startswith("http"):
        return False, "Invalid or missing Discord Webhook URL."
    payload = {"content": content_text}
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Python-DSP-CommandCenter",
    }
    try:
        req = urllib.request.Request(webhook_url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as response:
            if response.status in [200, 204]:
                return True, "Successfully published announcement to Discord!"
            return False, f"Discord returned HTTP status {response.status}"
    except Exception as e:
        return False, f"Failed to post to Discord: {str(e)}"


def generate_discord_schedule(schedule_df, week_str="18-Oct to 24-Oct"):
    if schedule_df is None or schedule_df.empty:
        return "```\nNo weekly schedule available.\n```"

    df = schedule_df.copy()
    if "Last Name" not in df.columns or "First Name" not in df.columns:
        if "Driver Name" in df.columns:
            def split_name(val):
                parts = str(val).strip().split(" ", 1)
                return (parts[1], parts[0]) if len(parts) == 2 else (parts[0], "")
            df["Last Name"], df["First Name"] = zip(*df["Driver Name"].apply(split_name))
        else:
            df["Last Name"], df["First Name"] = "Driver", ""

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
        if s == "DRIVER":
            return "Driver"
        if s == "ORE":
            return "ORE"
        if s in ["ORE - RIDER", "ORE-RIDER", "RIDER"]:
            return "Rider"
        if s == "SWEEPER":
            return "Sweeper"
        if s == "HELPER":
            return "Helper"
        if s in ["OPS-AM", "OPS-PM", "OPS", "OPS DISPATCH", "OPS CLOSEOUT"]:
            return "OPS"
        if s in ["ON-CALL", "ON CALL", "STANDBY"]:
            return "OnCall"
        if s in ["RQST OFF", "REQUEST OFF", "PTO", "RQSTOFF"]:
            return "RqstOff"
        return ""

    for d in DAY_ORDER:
        df[d] = df[day_col_map[d]].apply(clean_shift)

    df = df.sort_values(by=["First Name", "Last Name"], ascending=[True, True]).reset_index(drop=True)
    header_str = (
        f"{'Last Name':<12} | {'First Name':<10} | {'Sun':<7} | {'Mon':<7} |"
        f" {'Tue':<7} | {'Wed':<7} | {'Thu':<7} | {'Fri':<7} | {'Sat':<7}"
    )
    lines = [
        f"**📅 WEEKLY DISPATCH SCHEDULE ({week_str.upper()})**",
        "```text",
        header_str,
        "-" * len(header_str),
    ]
    for _, row in df.iterrows():
        lines.append(
            f"{str(row['Last Name'])[:12]:<12} | {str(row['First Name'])[:10]:<10} |"
            f" {str(row['Sun'])[:7]:<7} | {str(row['Mon'])[:7]:<7} | {str(row['Tue'])[:7]:<7} |"
            f" {str(row['Wed'])[:7]:<7} | {str(row['Thu'])[:7]:<7} | {str(row['Fri'])[:7]:<7} |"
            f" {str(row['Sat'])[:7]:<7}"
        )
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
    if not REPORTLAB_AVAILABLE:
        raise ImportError(
            "The 'reportlab' package is required for PDF export. Add 'reportlab' to requirements.txt."
        )

    buffer = io.BytesIO()
    page_w, page_h = landscape(letter)
    c = canvas.Canvas(buffer, pagesize=(page_w, page_h))
    margin_x = 34
    usable_w = page_w - (2 * margin_x)

    if schedule_df is None or schedule_df.empty:
        df = pd.DataFrame(columns=["Driver Name"] + day_headers)
    else:
        df = schedule_df.sort_values(
            by="Driver Name",
            key=lambda s: s.fillna("").astype(str).str.strip().str.lower(),
            ascending=True,
        ).reset_index(drop=True)

    col_map = {
        d_prefix: (
            day_headers[i]
            if i < len(day_headers) and day_headers[i] in df.columns
            else _find_day_column(df.columns, d_prefix)
        )
        for i, d_prefix in enumerate(DAY_ORDER)
    }

    def format_pdf_cell(val):
        s = str(val).strip() if pd.notna(val) else ""
        u = s.upper()
        if u in ["", "NAN", "NONE", "OFF", "🚫 OFF", "RQST OFF", "REQUEST OFF", "PTO", "RQSTOFF"]:
            return ""
        if u in ["OPS-AM", "OPS-PM", "OPS", "OPS DISPATCH", "OPS CLOSEOUT"]:
            return "OPS"
        if u == "DRIVER":
            return "Driver"
        if u == "ORE":
            return "ORE"
        if u in ["ORE - RIDER", "ORE-RIDER"]:
            return "ORE-Rider"
        if u == "SWEEPER":
            return "Sweeper"
        if u == "HELPER":
            return "Helper"
        if u in ["ON-CALL", "ON CALL", "STANDBY"]:
            return "On-Call"
        return s

    formatted_rows = []
    for _, row in df.iterrows():
        member_name = str(row.get("Driver Name", "")).strip()
        if not member_name:
            continue
        day_cells, active_days = [], 0
        for d_prefix in DAY_ORDER:
            src_col = col_map.get(d_prefix)
            cell_txt = format_pdf_cell(row.get(src_col, "")) if src_col else ""
            if cell_txt and cell_txt != "On-Call":
                active_days += 1
            day_cells.append(cell_txt)
        formatted_rows.append([member_name] + day_cells + [str(active_days)])

    if not formatted_rows:
        formatted_rows = [["No scheduled team members", "", "", "", "", "", "", "", "0"]]

    local_today = get_local_now().date()
    if day_dates and len(day_dates) >= 7:
        start_dt, end_dt = day_dates[0], day_dates[6]
        date_range_str = f"{start_dt.strftime('%b %d, %Y')} - {end_dt.strftime('%b %d, %Y')}"
        week_start_iso = start_dt.strftime("%Y-%m-%d")
        col_headers = ["Team member"] + [f"{d.strftime('%a')}\n{d.strftime('%m-%d')}" for d in day_dates[:7]] + ["Days"]
    else:
        date_range_str = local_today.strftime("%b %d, %Y")
        week_start_iso = local_today.strftime("%Y-%m-%d")
        col_headers = ["Team member"] + DAY_ORDER + ["Days"]

    generated_str = local_today.strftime("%m/%d/%Y")
    rev_text = revision_label or (f"Week {int(week_num):02d}" if week_num is not None else "Active Schedule")
    total_pages = max(1, math.ceil(len(formatted_rows) / rows_per_page))
    col_widths = [180] + [72] * 7 + [40]

    for page_idx in range(total_pages):
        chunk = formatted_rows[page_idx * rows_per_page : (page_idx + 1) * rows_per_page]
        badge_x, badge_y, badge_w, badge_h = margin_x, page_h - 68, 54, 34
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
        c.drawString(text_x, page_h - 85, "SCHEDULE ASSIGNMENTS | Weekly notes excluded")

        box_w, box_h = 138, 46
        box_x, box_y = page_w - margin_x - box_w, page_h - 82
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
        c.drawRightString(box_x + box_w - 8, box_y + 8, f"Generated {generated_str}")

        header_line_y = page_h - 94
        c.setStrokeColor(colors.HexColor("#E5E7EB"))
        c.setLineWidth(0.8)
        c.line(margin_x, header_line_y, page_w - margin_x, header_line_y)

        table_data = [col_headers] + chunk
        tbl = Table(table_data, colWidths=col_widths, rowHeights=[26] + [23] * len(chunk))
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
                tbl_style.add("BACKGROUND", (0, r_idx), (-1, r_idx), colors.HexColor("#FAFAFA"))
            for c_idx in range(1, 8):
                val = table_data[r_idx][c_idx]
                if val == "OPS":
                    tbl_style.add("BACKGROUND", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#EEF2FF"))
                    tbl_style.add("TEXTCOLOR", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#1E3A8A"))
                    tbl_style.add("FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold")
                elif val in ["ORE", "ORE-Rider"]:
                    tbl_style.add("BACKGROUND", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#F3E8FF"))
                    tbl_style.add("TEXTCOLOR", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#6B21A8"))
                    tbl_style.add("FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold")
                elif val == "Sweeper":
                    tbl_style.add("BACKGROUND", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#FEF3C7"))
                    tbl_style.add("TEXTCOLOR", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#92400E"))
                    tbl_style.add("FONTNAME", (c_idx, r_idx), (c_idx, r_idx), "Helvetica-Bold")
                elif val == "Helper":
                    tbl_style.add("BACKGROUND", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#ECFDF5"))
                    tbl_style.add("TEXTCOLOR", (c_idx, r_idx), (c_idx, r_idx), colors.HexColor("#065F46"))

        tbl.setStyle(tbl_style)
        _, tbl_h = tbl.wrapOn(c, usable_w, page_h)
        tbl.drawOn(c, margin_x, header_line_y - 10 - tbl_h)

        c.setStrokeColor(colors.HexColor("#E5E7EB"))
        c.setLineWidth(0.7)
        c.line(margin_x, 42, page_w - margin_x, 42)
        c.setFillColor(colors.HexColor("#6B7280"))
        c.setFont("Helvetica", 7.5)
        c.drawString(margin_x, 29, "Days excludes blank, Off, On-Call, PTO and Requested off. Blank means unassigned.")
        c.drawString(margin_x, 18, f"JNA Logistics | {week_start_iso}")
        c.drawRightString(page_w - margin_x, 18, f"Page {page_idx + 1} of {total_pages}")

        if page_idx < total_pages - 1:
            c.showPage()

    c.save()
    buffer.seek(0)
    return buffer.getvalue()


def generate_discord_top_drivers(top_drivers_df, week_str="2026-W41", min_pkg_threshold=100):
    if top_drivers_df is None or top_drivers_df.empty:
        return "No scorecard metrics available."
    md = f"🏆 **TOP DRIVER RECOGNITION - WEEK {week_str.upper()}** 🏆\n"
    md += "Congratulations to our top performing Delivery Associates of the week! Thank you for your dedication to safety and delivery excellence!\n\n"
    medals = ["🥇 **1ST PLACE**", "🥈 **2ND PLACE**", "🥉 **3RD PLACE**", "⭐ **TOP PERFORMER**", "⭐ **TOP PERFORMER**"]
    score_col = "Unified_Composite_Score" if "Unified_Composite_Score" in top_drivers_df.columns else "Overall Score"
    filtered_df = (
        top_drivers_df[top_drivers_df["Packages Delivered"] >= min_pkg_threshold].copy()
        if "Packages Delivered" in top_drivers_df.columns
        else top_drivers_df.copy()
    )
    sorted_top = filtered_df.sort_values(by=[score_col, "Packages Delivered"], ascending=[False, False]).reset_index(drop=True)
    for idx, row in sorted_top.head(5).iterrows():
        medal = medals[idx] if idx < len(medals) else "⭐ **TOP PERFORMER**"
        md += f"{medal}: **{row['Driver Name']}**\n"
        md += f"   • DQI Score: `{row[score_col]}` | Standing: `{row.get('Overall Standing', 'Platinum')}` | FICO: `{row.get('FICO', '850')}` | Packages: `{row.get('Packages Delivered', '0')}`\n\n"
    return md + "Keep up the fantastic work team! 🚛💨"
