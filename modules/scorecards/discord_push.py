import os
import re
import time
import pandas as pd
import requests
from engine import (
    MASTER_DRIVERS_PATH,
    load_local_attendance_log,
    load_local_drivers,
    load_local_incidents_log,
    safe_save_dataframe,
)

from .common import _amazon_week_to_month_info, find_best_driver_match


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
    avg_dep = pd.to_numeric(row.get("Avg_Dep_Diff_Min"), errors="coerce")
    pace_bonus = float(pd.to_numeric(row.get("Pace_Bonus", 0), errors="coerce") or 0.0)
    if pd.notna(avg_sph) or pd.notna(avg_ot) or pd.notna(avg_stem):
        pace_parts = []
        if pd.notna(avg_sph):
            pace_parts.append(f"SPH: **{avg_sph:.1f}**")
        if pd.notna(avg_ot):
            pace_parts.append(f"Ahead/Behind: **{avg_ot:+.0f} min**")
        if pd.notna(avg_stem):
            pace_parts.append(f"Outbound Stem Diff: **{avg_stem:+.0f} min**")
        if pace_bonus > 0:
            pace_parts.append(f"Bonus: **+{pace_bonus:.1f} pt**")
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

    pace_pen = float(pd.to_numeric(row.get("Pace_Penalty", 0), errors="coerce") or 0.0)
    if pace_pen > 0:
        pace_reasons = []
        if pd.notna(avg_ot) and avg_ot > 15.0:
            pace_reasons.append(f"avg **{avg_ot:+.0f} min** behind schedule")
        if pd.notna(avg_stem):
            station_delay = max(0.0, float(avg_dep)) if pd.notna(avg_dep) else 0.0
            if (float(avg_stem) - station_delay) > 10.0:
                pace_reasons.append(f"slow roll-out (**{float(avg_stem) - station_delay:+.0f} min** over planned stem)")
        detail = " | ".join(pace_reasons) if pace_reasons else "pace / stem variance"
        coaching_items.append(f"• **Route Pace & Roll-Out (-{pace_pen:.1f} pt):** {detail}")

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

                try:
                    post_scorecard_to_thread(bot_token=token, thread_id=thread_id, message_text=msg_text)
                except requests.exceptions.HTTPError as http_err:
                    status_code = http_err.response.status_code if http_err.response is not None else None
                    if status_code == 404:
                        dead_thread_id = thread_id
                        candidate_id = existing_threads.get(expected_thread_key)
                        if candidate_id and candidate_id != dead_thread_id:
                            thread_id = candidate_id
                        else:
                            thread_id, member_warn = create_private_scorecard_thread(
                                bot_token=token,
                                channel_id=chan_id,
                                driver_name=matched_name,
                                discord_user_id=discord_id,
                            )
                            existing_threads[expected_thread_key] = str(thread_id)
                            created_threads += 1
                            if member_warn:
                                failed.append(f"{matched_name}: {member_warn}")

                        roster.loc[match_mask, "Scorecard_Thread_ID"] = str(thread_id)
                        roster_dirty = True
                        post_scorecard_to_thread(bot_token=token, thread_id=thread_id, message_text=msg_text)
                    else:
                        raise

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
