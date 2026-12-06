"""Fail closed when research is accidentally pointed at an operational broker."""

import os
from urllib.parse import urlsplit


def broker_isolated():
    research = os.environ.get("MTF_PATTERNS_BROKER_URL")
    if not research:
        return False

    def address(url):
        parsed = urlsplit(url)
        return parsed.hostname, parsed.port or 6379

    for name in (
        "REDIS_URL",
        "CELERY_BROKER_URL",
        "MTF_LIVE_BROKER_URL",
        "MTF_CONTROL_BROKER_URL",
    ):
        live = os.environ.get(name)
        if live and address(live) == address(research):
            return False
    return True
