"""One calendar boundary for check-in state, independent of host timezone."""
from datetime import datetime
from zoneinfo import ZoneInfo

CHECKIN_TZ = ZoneInfo('Asia/Shanghai')


def checkin_day(now=None):
    return (now or datetime.now(CHECKIN_TZ)).astimezone(CHECKIN_TZ).date().isoformat()
