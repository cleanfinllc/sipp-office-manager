"""
Office Manager — Base Agent
==========================
Abstract base class that all agent wrappers inherit from.
Each agent runs its tool's Python script as a subprocess and
captures stdout/stderr for Gemini review.
"""

from __future__ import annotations

import structlog
import os
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path

from core.proc import agent_timeout, kill_tree, popen_tree

logger = structlog.get_logger(__name__)

class AgentResult:
    """Holds the output of a single agent run."""

    def __init__(self, agent_key: str, agent_name: str,
                 returncode: int, stdout: str, stderr: str,
                 duration_seconds: float, args_used: list):
        self.agent_key = agent_key
        self.agent_name = agent_name
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.duration_seconds = duration_seconds
        self.args_used = args_used
        self.succeeded = returncode == 0

    def __repr__(self):
        status = "OK" if self.succeeded else f"FAILED({self.returncode})"
        return f"<AgentResult {self.agent_key} {status} {self.duration_seconds:.1f}s>"

class InvalidParams(ValueError):
    """A wrapper's ``build_args`` rejected the caller's parameters.

    Raise THIS, not a bare ``ValueError``, when a parameter fails validation
    (bank_downloader's ``--month`` shape). ``BaseAgent.run`` turns it into a
    failed AgentResult (rc=1, ``Validation failed: …``) the way
    ``validate_environment`` does. A bare ``ValueError`` is a programming error
    and still propagates — catching all of them would relabel a bug in any of
    the ~20 wrappers as bad input.
    """


class BaseAgent(ABC):
    """
    Abstract base for all tool agents.

    Subclasses must implement:
      - key: str         — unique identifier (matches office-config.json key)
      - name: str        — human-readable name
      - project_path: Path — absolute path to the sibling project
      - script: str      — relative path to the main script within project_path
      - build_args(params: dict) -> list   — build CLI arg list from routing params
    """

    # ── Subclass must define these ─────────────────────────────────────────────
    key: str = ""
    name: str = ""
    script: str = ""
    project_path_str: str = ""  # set from office-config.json

    def __init__(self, config: dict):
        """
        config: agent's entry from office-config.json["agents"][key]
        """
        self.config = config
        # Resolve to absolute so the path stays correct when subprocess changes cwd
        self.project_path = Path(config.get("project_path", self.project_path_str)).resolve()
        # Normalize backslash separators so Windows-authored configs work on Linux
        script_str = config.get("script", self.script).replace("\\", "/")
        self.script_path = self.project_path / script_str

    # ── Subclass interface ─────────────────────────────────────────────────────

    @abstractmethod
    def build_args(self, params: dict) -> list[str]:
        """
        Convert routing parameters (from the router) into CLI argument list.
        Example: {"--months": "3"} → ["--months", "3"]
        """
        ...

    def validate_environment(self) -> tuple[bool, str]:
        """
        Check that the project exists and the script is runnable.
        Returns (ok, message).
        Subclasses can override to add extra checks.
        """
        if not self.project_path.exists():
            return False, f"Project folder not found: {self.project_path}"
        if not self.script_path.exists():
            return False, f"Script not found: {self.script_path}"
        return True, "OK"

    # ── Execution ──────────────────────────────────────────────────────────────

    def _run_script(self, script_path: Path, extra_args: list[str],
                    plan: bool = False, timeout: int | None = None) -> AgentResult:
        """Execute *script_path* as a subprocess and return an AgentResult.

        `plan` prints the command and runs nothing. It is deliberately NOT
        called dry_run any more: an agent dry run RUNS the agent.
        """
        cmd = [sys.executable, str(script_path)] + extra_args
        if timeout is None:
            timeout = agent_timeout()

        if plan:
            print(f"\n[PLAN] Would execute:\n  cd {self.project_path}")
            print(f"  {' '.join(cmd)}\n")
            return AgentResult(
                self.key, self.name, returncode=0,
                stdout="[PLAN] Not executed",
                stderr="", duration_seconds=0.0, args_used=extra_args
            )

        logger.info(f"[{self.key}] Starting: {' '.join(cmd)}")
        print(f"\n{'='*60}")
        print(f"  🚀  {self.name}")
        print(f"  📁  {self.project_path.name}")
        print(f"  ⚙️   {self.script_path.name} {' '.join(extra_args)}")
        print(f"{'='*60}")

        start = time.time()
        stdout_lines = []
        stderr_lines = []

        t_out = t_err = None
        try:
            proc = popen_tree(
                cmd,
                cwd=str(self.project_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._build_env()
            )

            # Drain BOTH pipes concurrently, echoing each line as it arrives.
            #
            # Draining stdout to EOF before touching stderr deadlocks once the
            # child writes more than the stderr pipe buffer (~64 KB on Linux):
            # the child blocks on a full stderr pipe while the parent waits on
            # stdout, and the run hangs until `timeout` (recorded rc=-1).
            #
            # Echoing stderr matters just as much. The agents log via structlog
            # to STDERR as JSON, so before this Cloud Logging held only the
            # wrapper banners — diagnosing a Cloud Run run meant reading the
            # `runs` row, which kept only stderr[-500:].
            def _drain(stream, sink, echo):
                for line in stream:
                    sink.append(line)
                    print(line, end="", file=echo)

            t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_lines, sys.stdout))
            t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_lines, sys.stderr))
            t_out.daemon = t_err.daemon = True
            t_out.start()
            t_err.start()

            proc.wait(timeout=timeout)

            duration = time.time() - start
            returncode = proc.returncode

        except subprocess.TimeoutExpired:
            # Whole process group, not just the wrapper: its sub-steps would
            # otherwise keep writing after the run is recorded as TIMEOUT.
            kill_tree(proc)
            duration = time.time() - start
            returncode = -1
            stderr_lines.append(f"TIMEOUT after {timeout}s")
            logger.error(f"[{self.key}] Timed out after {timeout}s")

        except Exception as e:
            duration = time.time() - start
            returncode = -2
            stderr_lines.append(f"Exception: {e}")
            logger.error(f"[{self.key}] Exception: {e}")

        finally:
            # Join AFTER a possible kill, so a timeout does not leave the reader
            # threads blocked on a pipe nobody will close.
            for t in (t_out, t_err):
                if t is not None:
                    t.join(timeout=5)

        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_lines)

        status_icon = "✅" if returncode == 0 else "❌"
        print(f"\n{status_icon}  {self.name} finished in {duration:.1f}s (exit code {returncode})")

        return AgentResult(
            agent_key=self.key,
            agent_name=self.name,
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=duration,
            args_used=extra_args
        )

    # Spellings of the agent-preview flag as they arrive from the router, the
    # CLI REMAINDER and the dashboard's flag dict.
    _DRY_RUN_KEYS = ("dry_run", "dry-run", "--dry-run", "--dry_run")

    @classmethod
    def wants_dry_run(cls, params: dict) -> bool:
        """True when the caller asked for the AGENT's preview mode."""
        return any(params.get(k) not in (None, False, "", "false", "0")
                   for k in cls._DRY_RUN_KEYS)

    def resolved_args(self, params: dict) -> list[str]:
        """The exact argv tail the script receives: ``build_args`` plus the
        --dry-run passthrough. ``runs.args`` records this, so a run shows what
        it was really launched with.

        The flag reaches the script from HERE, not from each build_args.
        build_args is a hand-written whitelist per agent, and only 4 of the
        21 wrappers offering a Dry run checkbox emitted --dry-run — so even
        once the CLI stopped swallowing the flag, seventeen agents would
        still have dropped it silently and run for real. A single append is
        the one place that cannot drift; test_dry_run_flag_parity.py checks
        every one of those scripts actually defines the argument.
        """
        extra_args = self.build_args(params or {})
        if self.wants_dry_run(params or {}) and "--dry-run" not in extra_args:
            extra_args = list(extra_args) + ["--dry-run"]
        return extra_args

    def run(self, params: dict = None, plan: bool = False,
            timeout: int | None = None) -> AgentResult:
        """
        Execute the agent's script as a subprocess.

        Args:
            params:   Dict of routing parameters from the router. A truthy
                      dry_run in here is the AGENT's preview mode and is passed
                      through to the script as --dry-run.
            plan:     If True, print what WOULD run and execute nothing. This
                      is the orchestrator's own dry run (`--plan`), not the
                      agent's; the two used to share the name `dry_run`, which
                      is what made the dashboard's Dry run checkbox a silent
                      no-op on the cloud path.
            timeout:  Max seconds before killing the process tree. Default:
                      SIPP_AGENT_TIMEOUT (injected by infra as the Cloud Run job
                      timeout minus a margin), else 3600.

        Returns:
            AgentResult with stdout, stderr, returncode, duration
        """
        params = params or {}

        # Validate first
        ok, msg = self.validate_environment()
        if not ok:
            logger.error(f"[{self.key}] Validation failed: {msg}")
            return AgentResult(
                self.key, self.name, returncode=1,
                stdout="", stderr=f"Validation failed: {msg}",
                duration_seconds=0.0, args_used=[]
            )

        try:
            extra_args = self.resolved_args(params)
        except InvalidParams as exc:
            # A wrapper validates its own params here (bank_downloader's
            # --month). Before this, the call was unguarded, so a bad value
            # escaped `office_manager.py run` as a raw traceback and no run
            # result was recorded. Mirror validate_environment: a failed
            # AgentResult with a readable reason. Only InvalidParams — a bare
            # ValueError is a bug in the wrapper and must stay loud.
            logger.error(f"[{self.key}] Invalid parameters: {exc}")
            return AgentResult(
                self.key, self.name, returncode=1,
                stdout="", stderr=f"Validation failed: {exc}",
                duration_seconds=0.0, args_used=[]
            )
        return self._run_script(self._resolve_script(), extra_args,
                                plan=plan, timeout=timeout)

    def _resolve_script(self) -> Path:
        """Which script this run executes. Override to dispatch on build_args
        state (om_manager picks a sub-step script) WITHOUT reimplementing run()
        — a copied run() silently misses everything added to the original, and
        the dry-run passthrough above is exactly that kind of addition."""
        return self.script_path

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _build_env(self) -> dict:
        """Build environment variables for the subprocess."""
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    # Spellings that mean the same thing to different scripts. Applied only
    # when the script does not define the spelling the caller used.
    FLAG_ALIASES = {
        "no-email": ("no-summary",),
        "no-summary": ("no-email",),
    }
    # Positional params (`office_manager.py run x some/path`) arrive as "path".
    _POSITIONAL_KEYS = ("path", "folder", "directory")

    def forward_known_flags(self, params: dict, script_path=None) -> list[str]:
        """Translate *params* into the argv tail *script_path* accepts, DERIVED
        from that script's own ``add_argument`` calls (core/script_flags.py).

        This replaces every hand-written whitelist. The two dispatch paths
        (the dashboard running the script directly, Cloud Run going through
        ``office_manager.py run``) used to accept different flag sets, so a Run
        modal flag was silently dropped in production (CLAUDE.md, "An agent
        wrapper's flag whitelist can silently drop a flag").

        Rules, each from a measured failure:
          * the key is normalised (``--no-email`` / ``no_email`` / ``--no_email``
            are one flag) and matched against the script's option strings and
            argparse ``dest``; ``FLAG_ALIASES`` bridges ``--no-email`` <->
            ``--no-summary``;
          * a boolean flag emits only when truthy; ``"false"``/``0``/``""`` skip;
          * a value flag with no value (``--year`` -> ``True``) or a bad
            ``type=int`` value raises ``InvalidParams`` rather than reaching
            argparse as exit 2;
          * ``nargs="+"`` flags split a whitespace-joined value into tokens;
          * two flags from one mutually-exclusive group raise ``InvalidParams``;
          * a flag the script does not define raises ``InvalidParams`` when it
            carries a value — the run is refused, never run live without it.
            Scripts that use ``parse_known_args`` get unknown flags verbatim.
        """
        from core.script_flags import (
            accepts_unknown, norm, script_flags, script_readable)

        path = script_path or self.script_path
        flags = script_flags(path)
        if not script_readable(path):
            # Flags unknown, not empty: forward verbatim (validate_environment
            # reports a missing script; nothing here can judge the flags).
            return self._verbatim_args(params or {})
        by_name = {}
        for f in flags:
            for o in f.opts:
                by_name.setdefault(norm(o), f)
            by_name.setdefault(norm(f.dest), f)
        positional = next((f for f in flags if f.positional), None)
        unknown_ok = accepts_unknown(path)

        out: list[str] = []
        chosen: dict = {}      # group id -> option that claimed it
        tail: list[str] = []
        for key, value in (params or {}).items():
            n = norm(key)
            if n == "dry-run":
                # resolved_args() owns the agent-preview semantics; forward it
                # here only when truthy and the script defines it.
                if "--dry-run" in {o for f in flags for o in f.opts} \
                        and self.wants_dry_run({key: value}):
                    out.append("--dry-run")
                continue
            flag = by_name.get(n)
            if flag is None:
                for alt in self.FLAG_ALIASES.get(n, ()):
                    flag = by_name.get(alt)
                    if flag is not None:
                        break
            if flag is None or flag.positional:
                if (n in self._POSITIONAL_KEYS or flag is not None) \
                        and positional is not None \
                        and value not in (None, True, False, ""):
                    tail.append(str(value))
                    continue
                if unknown_ok:
                    out.extend(self._verbatim_args({key: value}))
                elif value in (None, False, "", "false", "False", "0"):
                    pass       # an unset flag asks for nothing
                else:
                    # Refuse the run. Dropping the flag and running anyway turned
                    # a mistyped or unsupported SAFETY flag (--no-email,
                    # --no-drafts, --month 2026-09) into a full live run on the
                    # default scope, with one [WARN] line in the log.
                    logger.warning("flag_not_accepted", agent=self.key, flag=str(key))
                    raise InvalidParams(
                        f"{self.key}: flag {key!r} is not defined by "
                        f"{Path(str(path)).name}; nothing was run")
                continue
            falsy = value in (None, False, "", "false", "False", "0")
            if flag.is_bool:
                if falsy:
                    continue
                if flag.primary in out:
                    continue   # --no-email + --no-summary alias: one flag
                emit = [flag.primary]
            else:
                if falsy:
                    continue
                if value is True:
                    raise InvalidParams(f"{flag.primary} needs a value")
                tokens = str(value).split() if flag.nargs in ("+", "*") else [str(value)]
                if flag.type_name in ("int", "float"):
                    conv = int if flag.type_name == "int" else float
                    for t in tokens:
                        try:
                            conv(t)
                        except ValueError:
                            raise InvalidParams(
                                f"{flag.primary} must be a {flag.type_name}, got {t!r}") from None
                emit = [flag.primary] + tokens
            if flag.group:
                prior = chosen.get(flag.group)
                if prior and prior != flag.primary:
                    raise InvalidParams(
                        f"{prior} and {flag.primary} cannot be used together")
                chosen[flag.group] = flag.primary
            out.extend(emit)
        return out + tail

    @staticmethod
    def _verbatim_args(params: dict) -> list[str]:
        """``{"--months": "3", "--rescan": True}`` -> ``["--months", "3", "--rescan"]``
        with ``dry_run`` -> ``--dry-run`` (argparse exits 2 on ``--dry_run``)."""
        args = []
        for k, v in params.items():
            k = "--" + str(k).lstrip("-").replace("_", "-")
            if v is True or v == "true":
                args.append(k)
            elif v is False or v == "false" or v is None:
                pass
            else:
                args.extend([k, str(v)])
        return args

    def describe(self) -> str:
        return self.config.get("description", self.name)