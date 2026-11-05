#!/usr/bin/env python3
"""Durable import worker. No shell, shared logs, raw credentials, or private errors."""
import argparse
import json
import os
from pathlib import Path
import time
from remote_catalog import atomic_json
from archive_meta import ImportFailure, perform_import


def run(job_path):
    job_path = Path(job_path)
    job = json.loads(job_path.read_text(encoding="utf-8-sig"))
    job.update(state="running", pid=os.getpid(), startedAt=time.time(), error=None)
    atomic_json(job_path, job)
    code = 1
    try:
        request = job["request"]
        result = perform_import(request["url"], request.get("destination", "sandbox"), request.get("light", True))
        job.update(state=result["status"], result=result, error=result.get("error"))
        code = 0 if result["status"] == "completed" else 2
    except ImportFailure as exc:
        job.update(state="failed", error=str(exc))
    except Exception:
        job.update(state="failed", error="The import worker failed. Existing saved records were kept.")
    finally:
        job.update(finishedAt=time.time(), exitCode=code)
        atomic_json(job_path, job)
        atomic_json(job_path.with_suffix(".log.json"), {k: job.get(k) for k in ("id", "state", "startedAt", "finishedAt", "exitCode", "error", "result")})
    return code


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--job", required=True)
    raise SystemExit(run(p.parse_args().job))
