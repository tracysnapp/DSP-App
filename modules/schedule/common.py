DAY_ORDER = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
FRONT_HALF_INDICES = [0, 1, 2, 3]  # Sun, Mon, Tue, Wed
BACK_HALF_INDICES = [3, 4, 5, 6]   # Wed, Thu, Fri, Sat
WORK_SHIFTS = ["Driver", "ORE", "ORE - Rider", "Sweeper", "Helper", "OPS-AM", "OPS-PM"]
ROUTE_DRIVER_SHIFTS = ["Driver", "ORE"]


def _find_day_column(columns, day_prefix):
    """Matches either 'Sun' or dated headers like 'Sun 15 Nov'."""
    prefix_lower = day_prefix.lower()
    if day_prefix in columns:
        return day_prefix
    return next(
        (c for c in columns if str(c).strip().lower().startswith(prefix_lower)),
        None,
    )
