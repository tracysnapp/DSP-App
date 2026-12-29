import datetime
import logging
import os
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv

    load_dotenv(override=False)
except ImportError:
    pass

# ---------------------------------------------------------
# TIMEZONE HELPERS (STATION DDK6 / ENTERPRISE - CENTRAL TIME)
# ---------------------------------------------------------
LOCAL_TZ = ZoneInfo("America/Chicago")


def get_local_now() -> datetime.datetime:
    """Returns timezone-aware current datetime in America/Chicago."""
    return datetime.datetime.now(LOCAL_TZ)


def get_local_today() -> datetime.date:
    """Returns current calendar date in America/Chicago."""
    return get_local_now().date()


def get_local_date() -> datetime.date:
    """Alias for get_local_today() returning current calendar date in America/Chicago."""
    return get_local_today()


# ---------------------------------------------------------
# CONFIGURATION & STORAGE ABSTRACTION
# ---------------------------------------------------------
K_SERVICE = os.getenv("K_SERVICE")
if K_SERVICE:
    STORAGE_MODE = "CLOUD"
else:
    STORAGE_MODE = os.getenv("STORAGE_MODE", "CLOUD").upper()

GCS_BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "dsp-app-storage")

MASTER_FLEET_PATH = os.getenv("MASTER_FLEET_PATH", "master_fleet.xlsx")
MASTER_PHONES_PATH = os.getenv("MASTER_PHONES_PATH", "master_phones.xlsx")
CLOSING_CHECKLIST_PATH = os.getenv("CLOSING_CHECKLIST_PATH", "closing_checklist_log.xlsx")
ACCESS_CODES_PATH = os.getenv("ACCESS_CODES_PATH", "access_codes.xlsx")
MASTER_DRIVERS_PATH = os.getenv("MASTER_DRIVERS_PATH", "master_drivers.xlsx")
SCHEDULES_DIR = os.getenv("SCHEDULES_DIR", "schedules")
ROSTERS_1730_DIR = os.getenv("ROSTERS_1730_DIR", "rosters_1730")
LONG_RANGE_PTO_PATH = os.getenv("LONG_RANGE_PTO_PATH", "long_range_pto.xlsx")
WEEKLY_TARGETS_PATH = os.getenv("WEEKLY_TARGETS_PATH", "weekly_targets.json")
STANDING_SCHEDULES_PATH = os.getenv("STANDING_SCHEDULES_PATH", "standing_schedules.json")
SCORECARDS_PATH = os.getenv("SCORECARDS_PATH", "master_scorecards.xlsx")
ATTENDANCE_LOG_PATH = os.getenv("ATTENDANCE_LOG_PATH", "attendance_log.xlsx")
INCIDENTS_LOG_PATH = os.getenv("INCIDENTS_LOG_PATH", "master_incidents.xlsx")
RESCUES_LOG_PATH = os.getenv("RESCUES_LOG_PATH", "master_rescues.xlsx")
HISTORY_DIR = os.getenv("HISTORY_DIR", "history")
LOG_FILE_PATH = os.getenv("DISPATCH_LOG_PATH", "dispatch_audit.log")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS")
DISPATCH_USER = os.getenv("DISPATCH_USER", "dispatch")
DISPATCH_PASS = os.getenv("DISPATCH_PASS")
APP_ACCESS_PIN = os.getenv("APP_ACCESS_PIN", "").strip()
REQUIRE_LOGIN = os.getenv("REQUIRE_LOGIN", "false").strip().lower() in ("1", "true", "yes")

USER_CREDENTIALS = {
    ADMIN_USER: {
        "password": ADMIN_PASS if ADMIN_PASS else "jna2026!",
        "role": "Admin",
        "name": "Operations Manager",
    },
    DISPATCH_USER: {
        "password": DISPATCH_PASS if DISPATCH_PASS else "ddk6dispatch",
        "role": "Dispatcher",
        "name": "Dispatch Desk",
    },
}


# ---------------------------------------------------------
# LOGGING SETUP
# ---------------------------------------------------------
class LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.datetime.fromtimestamp(record.created, tz=LOCAL_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.isoformat()


_handler = (
    logging.FileHandler(LOG_FILE_PATH)
    if STORAGE_MODE == "LOCAL"
    else logging.StreamHandler()
)
_handler.setFormatter(
    LocalTimeFormatter(
        fmt="%(asctime)s [%(levelname)s] (User: %(user)s) - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
)
_root_logger = logging.getLogger("DispatchAudit")
_root_logger.setLevel(logging.INFO)
if not _root_logger.handlers:
    _root_logger.addHandler(_handler)


def log_dispatch_action(action_msg, username="System"):
    """Logs dispatch operations with Central Time timestamps."""
    _root_logger.info(action_msg, extra={"user": username or "System"})
