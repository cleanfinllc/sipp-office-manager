"""One definition of "are we on a managed cloud runtime?".

``configure_logging`` (JSON log format), the monitoring token write-back gate
(``core/providers/monitoring/local_overlay.py``) and the QBO credential
write-back gate (``core/qbo_creds.py``) must all agree on this answer — the
first two carried separate copies of the signal list and drifted (the
``K_JOB`` fiction survived in one copy because ``LOG_FORMAT=json`` masked it
in the other). Same rule as ``core/inverter_names.py`` and
``core/gcp_jobs.py``: one definition, the readers import it.

Only signals the cloud RUNTIME itself injects count. Two traps, both hit live:

* ``K_JOB`` does not exist — Cloud Run jobs set ``CLOUD_RUN_JOB``. The
  fictional name made the monitoring write-back gate False inside a real
  job, so a freshly rotated Enphase chain died with its container
  (2026-08-17T00:11Z, forced-rotation test).
* ``CLOUD_RUN=1`` must NOT be trusted: ``cloud-entrypoint.sh`` exports it
  unconditionally and docker-compose runs that same entrypoint, so it is set
  in LOCAL containers too — trusting it pushes dev rotations into the
  tenant's Secret Manager.
"""

import os

_CLOUD_RUNTIME_VARS = (
    "K_SERVICE",                       # GCP Cloud Run service (runtime-set)
    "CLOUD_RUN_JOB",                   # GCP Cloud Run job (runtime-set)
    "ECS_CONTAINER_METADATA_URI_V4",   # AWS ECS Fargate
    "AWS_EXECUTION_ENV",               # AWS Lambda / ECS EC2
    "CLOUD_PLATFORM",                  # azure / generic container
)


def on_cloud() -> bool:
    """True on a recognised cloud runtime (see module docstring for the traps)."""
    return any(os.environ.get(v) for v in _CLOUD_RUNTIME_VARS)
