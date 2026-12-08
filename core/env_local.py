"""The one reader (and line writer) for ``.env.local``.

``.env.local`` is consumed by TWO kinds of reader, and they disagree about `$`:

* docker-compose loads it as an ``env_file`` and INTERPOLATES ``$VAR`` inside
  values, so a literal ``$`` has to be written ``$$`` (compose's own escape).
* every Python reader in this repo — ``deploy.py --action secrets``,
  ``run-infra-check.py``, the OAuth setup scripts — did ``line.partition("=")``
  and took the value verbatim, ``$$`` included.

Measured 2026-10-20: ``TESLA_CLIENT_SECRET`` contains a ``$``. It was escaped
``$$`` for compose on 2026-10-01, ``deploy.py`` uploaded the 27-character
``$$`` form to Secret Manager (``tesla-client-secret`` v11–v13), and every
Tesla token exchange in production answered ``unauthorized_client`` until the
value was corrected by hand. A reader that disagrees with the file's writer is
a credential that is wrong in exactly one of the two places that use it.

So: read with :func:`read_env_local` (compose rules — ``$$`` → ``$``, matching
quotes stripped, ``export`` and comments ignored) and write a value with
:func:`format_env_local_line` (``$`` → ``$$``). Never hand-roll either.
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = REPO_ROOT / ".env.local"


def parse_env_local(text: str) -> dict[str, str]:
    """Parse ``.env.local`` text with docker-compose ``env_file`` semantics."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip().rstrip("\r")
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        out[key] = value.replace("$$", "$")
    return out


def read_env_local(path: Path | None = None) -> dict[str, str]:
    """``{KEY: value}`` from ``.env.local`` (``{}`` when absent), un-escaped."""
    p = Path(path) if path else DEFAULT_PATH
    if not p.exists():
        return {}
    return parse_env_local(p.read_text(encoding="utf-8"))


def apply_env_local(path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load ``.env.local`` into ``os.environ`` (lowest priority unless override)."""
    values = read_env_local(path)
    for k, v in values.items():
        if override:
            os.environ[k] = v
        else:
            os.environ.setdefault(k, v)
    return values


def format_env_local_line(key: str, value: str) -> str:
    """One ``KEY=value`` line, with a literal ``$`` escaped for compose."""
    return f"{key}={value.replace('$', '$$')}"
