#!/usr/bin/env python3
"""Profile build_report_data to see new bottleneck distribution."""
import cProfile
import pstats
import io
import time
from pathlib import Path
from perf_store import Store
from perf_report_data import build_report_data

SESSION_ID = "360860f4e09b40d9967e34bdaba5ae1d"

store = Store(Path.home() / '.sysmonitor' / 'sessions.sqlite3')
pr = cProfile.Profile()
pr.enable()
data = build_report_data(store, SESSION_ID)
pr.disable()

s = io.StringIO()
ps = pstats.Stats(pr, stream=s).sort_stats("cumulative")
ps.print_stats(40)
print(s.getvalue())

s2 = io.StringIO()
ps2 = pstats.Stats(pr, stream=s2).sort_stats("tottime")
ps2.print_stats(30)
print(s2.getvalue())