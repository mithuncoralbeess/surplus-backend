"""
Lightweight performance & DB-latency diagnostic middleware (P3 Speed).

Adds `Server-Timing` and `X-Response-Time-Ms` headers to every response and logs
slow requests (> PERF_SLOW_THRESHOLD_MS, default 1000ms) with DB query counts so
remote-DB N+1 or sequential-query regressions are immediately visible.

Activation: mounted in config/settings.py MIDDLEWARE.
"""

import logging
import os
import time
from django.conf import settings
from django.db import connection

logger = logging.getLogger("perf")


class RequestTimingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.slow_ms = float(os.getenv("PERF_SLOW_THRESHOLD_MS", "1000"))

    def __call__(self, request):
        start = time.perf_counter()
        track_queries = bool(getattr(settings, "DEBUG", False)) or (
            os.getenv("PERF_TRACK_QUERIES", "False").lower() in ("true", "1", "t")
        )
        q_start = len(connection.queries) if track_queries else 0

        response = self.get_response(request)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        response["X-Response-Time-Ms"] = f"{elapsed_ms:.1f}"
        response["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"

        if track_queries:
            q_count = max(0, len(connection.queries) - q_start)
            response["X-DB-Queries"] = str(q_count)
            if elapsed_ms >= self.slow_ms:
                logger.warning(
                    "SLOW REQUEST: %s %s took %.1fms (%d SQL queries)",
                    request.method,
                    request.path,
                    elapsed_ms,
                    q_count,
                )
        elif elapsed_ms >= self.slow_ms:
            logger.warning(
                "SLOW REQUEST: %s %s took %.1fms",
                request.method,
                request.path,
                elapsed_ms,
            )

        return response
