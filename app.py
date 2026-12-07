import pandas as pd
import streamlit as st
from engine import (
    APP_ACCESS_PIN,
    CLOSING_CHECKLIST_PATH,
    REQUIRE_LOGIN,
    authenticate_user,
    cleanup_old_snapshots,
    get_local_now,
    get_local_today,
    list_snapshot_files,
    load_dataframe_auto,
    load_local_access_codes,
    load_local_attendance_log,
    load_local_drivers,
    load_local_fleet,
    load_local_incidents_log,
    load_local_phones,
    load_local_scorecards,
    load_snapshot_file,
    log_dispatch_action,
    save_daily_closing_checklist,
    save_snapshot_file,
    verify_access_pin,
)
from modules.roster import update_closing_checklist_assignments
from views.access_codes import render_access_codes_tab
from views.closing_checklist import render_closing_checklist_tab
from views.dispatch_roster import render_dispatch_roster_tab
from views.driver_directory import render_driver_directory_tab
from views.fleet_phones_view import render_fleet_tab
from views.rescues_view import render_rescues_tab
from views.scheduler_view import render_scheduler_tab
from views.scorecards_view import render_scorecards_tab

# Page Configuration
st.set_page_config(
    page_title="JNA Command Center",
    page_icon="🚛",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Tighten default Streamlit top padding and polish navigation bar spacing
st.markdown(
    """
    <style>
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 1.5rem;
        }
        header[data-testid="stHeader"] {
            height: 2.5rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

# ---------------------------------------------------------
# SESSION ACCESS GATE (OPTIONAL PIN OR FULL LOGIN VIA ENV)
# ---------------------------------------------------------
if "authenticated" not in st.session_state:
    st.session_state["authenticated"] = False

if not st.session_state["authenticated"]:
    if REQUIRE_LOGIN:
        st.markdown("## 🚛 JNA Operations Command Center")
        st.caption("Station DDK6 • Authorized Personnel Only")
        with st.form("login_form", clear_on_submit=False):
            u_in = st.text_input("Username")
            p_in = st.text_input("Password", type="password")
            submitted = st.form_submit_button("Sign In", use_container_width=True)
            if submitted:
                ok, role, display_name = authenticate_user(u_in, p_in)
                if ok:
                    st.session_state["authenticated"] = True
                    st.session_state["user_role"] = role
                    st.session_state["user_name"] = display_name
                    st.rerun()
                else:
                    st.error("Invalid username or password.")
        st.stop()
    elif APP_ACCESS_PIN:
        st.markdown("## 🚛 JNA Operations Command Center")
        st.caption("Station DDK6 • Enter Command Desk PIN")
        with st.form("pin_gate_form", clear_on_submit=True):
            pin_in = st.text_input("Access PIN", type="password", max_chars=20)
            submitted = st.form_submit_button("Unlock Workspace", use_container_width=True)
            if submitted:
                if verify_access_pin(pin_in):
                    st.session_state["authenticated"] = True
                    st.session_state["user_role"] = "Admin"
                    st.session_state["user_name"] = "Operations Manager"
                    log_dispatch_action(
                        "Unlocked Command Center via PIN gate.",
                        username="Operations Manager",
                    )
                    st.rerun()
                else:
                    st.error("Incorrect PIN.")
        st.stop()
    else:
        # Instant auto-authenticate when no PIN or login requirement is configured
        st.session_state["authenticated"] = True
        st.session_state["user_role"] = "Admin"
        st.session_state["user_name"] = "Operations Manager"

# ---------------------------------------------------------
# MASTER DATA INITIALIZATION & CALLBACKS
# ---------------------------------------------------------
if "snapshots_cleaned" not in st.session_state:
    cleanup_old_snapshots(days_to_keep=30)
    st.session_state["snapshots_cleaned"] = True

if "fleet_df" not in st.session_state or st.session_state["fleet_df"] is None:
    st.session_state["fleet_df"] = load_local_fleet()
if "phones_df" not in st.session_state or st.session_state["phones_df"] is None:
    st.session_state["phones_df"] = load_local_phones()
if "drivers_df" not in st.session_state or st.session_state["drivers_df"] is None:
    st.session_state["drivers_df"] = load_local_drivers()
if "scorecards_df" not in st.session_state or st.session_state["scorecards_df"] is None:
    st.session_state["scorecards_df"] = load_local_scorecards()
if "access_df" not in st.session_state or st.session_state["access_df"] is None:
    st.session_state["access_df"] = load_local_access_codes()
if "attendance_log_df" not in st.session_state or st.session_state["attendance_log_df"] is None:
    st.session_state["attendance_log_df"] = load_local_attendance_log()
if "incidents_log_df" not in st.session_state or st.session_state["incidents_log_df"] is None:
    st.session_state["incidents_log_df"] = load_local_incidents_log()

if "active_roster_label" not in st.session_state:
    st.session_state["active_roster_label"] = "None Loaded"

# --- AUTO-LOAD LATEST HISTORICAL SNAPSHOT & CLOSING CHECKLIST ON LAUNCH ---
if "current_roster" not in st.session_state:
    snapshot_files = list_snapshot_files()
    if snapshot_files:
        latest_snapshot = snapshot_files[0]
        loaded_latest_df = load_snapshot_file(latest_snapshot)
        if not loaded_latest_df.empty:
            st.session_state["current_roster"] = loaded_latest_df
            st.session_state["active_roster_label"] = latest_snapshot
        else:
            st.session_state["current_roster"] = None
    else:
        st.session_state["current_roster"] = None

if "closing_df" not in st.session_state or st.session_state["closing_df"] is None:
    saved_closing = load_dataframe_auto(CLOSING_CHECKLIST_PATH)
    if saved_closing is not None and not saved_closing.empty:
        st.session_state["closing_df"] = saved_closing.fillna("").astype(str).replace(
            ["nan", "NaN", "None", "<NA>"], ""
        )
    elif st.session_state.get("current_roster") is not None and not st.session_state["current_roster"].empty:
        update_closing_checklist_assignments(st.session_state["current_roster"], st.session_state)


def update_live_roster(
    new_roster_df,
    toast_msg="Roster updated successfully!",
    source_label=None,
):
    """Updates active roster in session state, syncs closing checklist, and saves snapshot to GCS."""
    st.session_state["current_roster"] = new_roster_df.copy()
    update_closing_checklist_assignments(new_roster_df, st.session_state)

    now_filename = f"roster_{get_local_now().strftime('%Y-%m-%d_%H%M')}.xlsx"
    saved_snap = save_snapshot_file(new_roster_df, now_filename)
    st.session_state["active_roster_label"] = (
        source_label if source_label else now_filename
    )

    saved_closing = True
    if (
        "closing_df" in st.session_state
        and st.session_state["closing_df"] is not None
        and not st.session_state["closing_df"].empty
    ):
        saved_closing = save_daily_closing_checklist(st.session_state["closing_df"])

    if saved_snap and saved_closing:
        st.toast(toast_msg, icon="💾")


# ---------------------------------------------------------
# SIDEBAR CONTROL PANEL
# ---------------------------------------------------------
with st.sidebar:
    st.title("🚛 JNA Command Desk")
    st.caption(
        f"Active Session: **{st.session_state.get('user_name', 'Operations Manager')}**"
        f" ({st.session_state.get('user_role', 'Admin')})"
    )

    if st.button(
        "🔄 Sync Cloud",
        use_container_width=True,
        help="Clear local cache and pull latest files from Cloud Storage.",
    ):
        st.cache_data.clear()
        st.session_state["gcs_generations"] = {}
        for key in [
            "fleet_df",
            "phones_df",
            "drivers_df",
            "scorecards_df",
            "access_df",
            "attendance_log_df",
            "incidents_log_df",
            "closing_df",
        ]:
            st.session_state[key] = None
        st.toast("Cloud data refreshed!", icon="🔄")
        st.rerun()

    st.markdown("---")

    # Live Active Roster Status Indicator
    current_roster = st.session_state.get("current_roster")
    if current_roster is not None and not current_roster.empty:
        st.success(
            f"**Active Roster ({len(current_roster)} routes)**\n\n"
            f"`{st.session_state.get('active_roster_label', 'Active')}`"
        )
    else:
        st.warning("**No Active Roster Loaded**\n\nUpload Cortex export below.")

    st.header("📋 Roster Import & History")

    cortex_file = st.file_uploader(
        "Upload Today's Cortex Route Export",
        type=["xlsx", "xls", "csv"],
        help="Upload the raw route export file directly from Cortex.",
    )

    st.markdown("---")
    st.subheader("📜 Historical Roster Snapshots")

    snapshot_files = list_snapshot_files()
    if snapshot_files:
        selected_snapshot = st.selectbox(
            "Load Saved Roster Snapshot",
            options=["Select Snapshot..."] + snapshot_files,
        )
        if selected_snapshot != "Select Snapshot...":
            if st.button("🔄 Restore Roster Snapshot", use_container_width=True):
                loaded_df = load_snapshot_file(selected_snapshot)
                if not loaded_df.empty:
                    update_live_roster(
                        loaded_df,
                        toast_msg=f"Loaded roster snapshot: {selected_snapshot}",
                        source_label=selected_snapshot,
                    )
                    log_dispatch_action(
                        f"Restored historical roster snapshot: {selected_snapshot}",
                        username=st.session_state.get("user_name"),
                    )
                    st.rerun()
                else:
                    st.error("Could not load selected snapshot file.")
    else:
        st.caption("No saved roster snapshots found in Cloud Storage.")

    if REQUIRE_LOGIN or APP_ACCESS_PIN:
        st.markdown("---")
        if st.button("🔒 Lock Session", use_container_width=True):
            st.session_state["authenticated"] = False
            st.rerun()

# ---------------------------------------------------------
# COMPACT WORKSPACE HEADER & NAVIGATION
# ---------------------------------------------------------
hdr_left, hdr_right = st.columns([3, 1])
with hdr_left:
    st.markdown("## 🚛 JNA Operations Command Center")
with hdr_right:
    today_str = get_local_today().strftime("%a, %b %d, %Y")
    st.markdown(
        f"<div style='text-align: right; padding-top: 0.75rem; color: gray;'>"
        f"<strong>Station DDK6</strong> &bull; {today_str}</div>",
        unsafe_allow_html=True,
    )

NAV_OPTIONS = [
    "📋 Dispatch Roster",
    "🚐 Fleet & Phones",
    "👥 Drivers & Attendance",
    "🚚 Rescues Log",
    "🔑 Access Codes",
    "📝 Closing Checklist",
    "📅 Scheduling",
    "📊 Scorecards",
]

active_view = st.segmented_control(
    "Workspace Navigation",
    options=NAV_OPTIONS,
    default=NAV_OPTIONS[0],
    label_visibility="collapsed",
    key="main_workspace_nav",
)

if not active_view:
    active_view = NAV_OPTIONS[0]

st.markdown("---")

# Render ONLY the active view to eliminate background GCS calls & lag
if active_view == "📋 Dispatch Roster":
    render_dispatch_roster_tab(cortex_file, update_live_roster)
elif active_view == "🚐 Fleet & Phones":
    render_fleet_tab()
elif active_view == "👥 Drivers & Attendance":
    render_driver_directory_tab()
elif active_view == "🚚 Rescues Log":
    render_rescues_tab()
elif active_view == "🔑 Access Codes":
    render_access_codes_tab(is_admin=True)
elif active_view == "📝 Closing Checklist":
    render_closing_checklist_tab()
elif active_view == "📅 Scheduling":
    render_scheduler_tab()
elif active_view == "📊 Scorecards":
    render_scorecards_tab()
