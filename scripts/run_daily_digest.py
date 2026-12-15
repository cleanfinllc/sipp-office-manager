#!/usr/bin/env python3
"""Daily digest — cloud-job wrapper around scheduler.py's internal digest.

The local scheduler runs make_digest_job() in-process at 18:00; in cloud there
is no scheduler.py service, so this wrapper lets Cloud Scheduler fire the same
logic as a Cloud Run Job (sipp-daily-digest).
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("sched", ROOT / "scheduler.py")
sched = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sched)

if __name__ == "__main__":
    cfg = sched.load_config()
    job = sched.make_digest_job(cfg)
    job()
    print("daily digest complete")
