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
        query_counter = [0]

        def _count_queries(execute, sql, params, many, context):
            query_counter[0] += 1
            return execute(sql, params, many, context)

        with connection.execute_wrapper(_count_queries):
            response = self.get_response(request)

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        q_count = query_counter[0]
        response["X-Response-Time-Ms"] = f"{elapsed_ms:.1f}"
        response["X-DB-Queries"] = str(q_count)
        response["Server-Timing"] = f"app;dur={elapsed_ms:.1f}, db;desc=\"{q_count} queries\""

        if elapsed_ms >= self.slow_ms:
            logger.warning(
                "SLOW REQUEST: %s %s took %.1fms (%d SQL queries)",
                request.method,
                request.path,
                elapsed_ms,
                q_count,
            )

        return response
