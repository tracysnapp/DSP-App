import datetime

import pandas as pd
from engine import get_local_date


def get_amazon_week_details(ref_date: datetime.date = None):
    """
    Calculates Amazon Sunday-Saturday week year, week number, date list, headers, and range label.
    Amazon counts the partial/opening week containing Jan 1 as Week 1, so the first full
    Sunday-start week of the year is Week 2.
    """
    if ref_date is None:
        ref_date = get_local_date()
    elif isinstance(ref_date, pd.Timestamp):
        ref_date = ref_date.date()

    days_since_sunday = (ref_date.weekday() + 1) % 7
    week_start = ref_date - datetime.timedelta(days=days_since_sunday)
    week_end = week_start + datetime.timedelta(days=6)

    amazon_year = week_start.year
    year_start = datetime.date(amazon_year, 1, 1)
    first_sun_offset = (6 - year_start.weekday()) % 7
    first_sunday = year_start + datetime.timedelta(days=first_sun_offset)

    if week_start < first_sunday:
        prev_year = amazon_year - 1
        prev_year_start = datetime.date(prev_year, 1, 1)
        prev_first_sun = prev_year_start + datetime.timedelta(
            days=(6 - prev_year_start.weekday()) % 7
        )
        amazon_year = prev_year
        prev_base = 1 if prev_year_start.weekday() == 6 else 2
        week_num = ((week_start - prev_first_sun).days // 7) + prev_base
    else:
        base_week = 1 if year_start.weekday() == 6 else 2
        week_num = ((week_start - first_sunday).days // 7) + base_week

    day_dates = [week_start + datetime.timedelta(days=i) for i in range(7)]
    day_headers = [d.strftime("%a %d %b") for d in day_dates]
    range_str = f"{week_start.strftime('%d-%b')} to {week_end.strftime('%d-%b')}"
    return amazon_year, week_num, day_dates, day_headers, range_str


def get_current_amazon_week_info(ref_date: datetime.date = None):
    """Returns (amazon_year, week_num) for the given date (defaults to local today)."""
    amazon_year, week_num, _, _, _ = get_amazon_week_details(ref_date)
    return amazon_year, week_num
