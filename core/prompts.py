"""AI prompts live in ``config/prompts/<id>.md`` — tracked in git, never in code.

Why files, and why git-only
---------------------------
A prompt is decision logic, so it is reviewed like code: one file per prompt,
diffable, with no tenant data in it. Tenant facts (company name, LLC and
vendor names, aliases) are RUNTIME VARIABLES filled from config and the
database, so the same tracked prompt serves every deployment and the public
repository carries no customer names.

There is deliberately NO ``config/local/prompts`` override tier. The rule is
"every prompt is in git": an override would let a deployment run instructions
nobody reviewed, which is exactly the drift the old in-code prompts were
protecting against. To change a prompt, change the tracked file.

File format
-----------
::

    ---
    id: om_case_agent            # must equal the file name
    task: ae_chat                # optional: the config/llm.json task it runs under
    description: one line
    variables: [company_name]    # every {{ name }} the body uses, no more, no less
    ---
    The prompt body. {{ company_name }} is substituted at render time.

The body is everything after the closing ``---`` line, minus ONE trailing
newline (the one every editor adds). A prompt whose text must end in a newline
therefore ends the file with a blank line.

Rendering
---------
Jinja2's SANDBOXED environment with ``StrictUndefined``: a missing variable is
an error, an undeclared extra one is an error, and nothing is HTML-escaped.
Untrusted text (vendor mail, documents) is only ever a variable VALUE — Jinja
never re-parses a value, so mail content cannot become template syntax. Never
build a template from data.

Traceability
------------
``render()`` returns a :class:`RenderedPrompt` — a ``str`` that also carries
``prompt_id`` and ``sha256`` of the exact rendered text. The single Gemini
request path (``core/llm_client._GeminiBackend._generate_content``) logs both
with the token usage, and the case agent stores the hash on ``agent_runs``, so
any decision traces to the exact instructions that produced it. The hash
replaces the hand-bumped ``PROMPT_VERSION`` string: editing a file changes the
hash; forgetting to bump a constant can no longer hide a change.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from jinja2 import StrictUndefined, meta
from jinja2.sandbox import SandboxedEnvironment

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "config" / "prompts"

_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)

_ENV = SandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
    keep_trailing_newline=True,
    trim_blocks=False,
    lstrip_blocks=False,
)


class PromptError(ValueError):
    """A prompt file is missing, malformed, or was rendered wrongly."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RenderedPrompt(str):
    """The rendered prompt text, plus where it came from.

    A ``str`` subclass so every existing call site (``system=...``) keeps
    working unchanged. Concatenating it yields a plain ``str`` — the result is
    no longer the reviewed prompt, so it rightly loses the id.
    """

    prompt_id: str
    sha256: str

    def __new__(cls, text: str, prompt_id: str):
        obj = super().__new__(cls, text)
        obj.prompt_id = prompt_id
        obj.sha256 = sha256_text(text)
        return obj

    @property
    def short_hash(self) -> str:
        return self.sha256[:12]


@dataclass(frozen=True)
class PromptTemplate:
    id: str
    body: str
    variables: tuple[str, ...]
    task: str | None
    description: str
    path: Path

    def render(self, **values) -> RenderedPrompt:
        declared = set(self.variables)
        given = set(values)
        missing = declared - given
        extra = given - declared
        if missing or extra:
            raise PromptError(
                f"prompt {self.id!r}: missing variables {sorted(missing)}, "
                f"undeclared variables {sorted(extra)}")
        try:
            text = _ENV.from_string(self.body).render(**values)
        except Exception as exc:  # jinja raises several types; one is enough here
            raise PromptError(f"prompt {self.id!r} failed to render: {exc}") from exc
        return RenderedPrompt(text, self.id)


def _parse(path: Path) -> PromptTemplate:
    # read_bytes: read_text would translate CRLF away before the check below.
    raw = path.read_bytes().decode("utf-8")
    if "\r" in raw:
        raise PromptError(f"{path.name}: CRLF line endings would change the hash per checkout")
    match = _FRONT.match(raw)
    if not match:
        raise PromptError(f"{path.name}: missing '---' front matter")
    try:
        meta_data = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise PromptError(f"{path.name}: front matter is not YAML: {exc}") from exc
    if not isinstance(meta_data, dict):
        raise PromptError(f"{path.name}: front matter must be a mapping")

    prompt_id = meta_data.get("id")
    if prompt_id != path.stem or not _ID_RE.match(str(prompt_id)):
        raise PromptError(f"{path.name}: id {prompt_id!r} must equal the file stem "
                          "and be lower_snake_case")
    variables = meta_data.get("variables") or []
    if not isinstance(variables, list) or not all(isinstance(v, str) for v in variables):
        raise PromptError(f"{path.name}: variables must be a list of names")

    body = raw[match.end():]
    if body.endswith("\n"):
        body = body[:-1]

    try:
        used = meta.find_undeclared_variables(_ENV.parse(body))
    except Exception as exc:
        raise PromptError(f"{path.name}: template syntax error: {exc}") from exc
    if used != set(variables):
        raise PromptError(
            f"{path.name}: variables declared {sorted(variables)} but the body "
            f"uses {sorted(used)}")

    task = meta_data.get("task")
    return PromptTemplate(
        id=prompt_id, body=body, variables=tuple(variables),
        task=str(task) if task else None,
        description=str(meta_data.get("description") or ""), path=path)


@lru_cache(maxsize=None)
def load(prompt_id: str) -> PromptTemplate:
    """The template for ``prompt_id``. Raises ``PromptError`` — never a default.

    A missing prompt is a deployment defect, not a reason to send the model an
    empty instruction.
    """
    if not _ID_RE.match(prompt_id or ""):
        raise PromptError(f"invalid prompt id {prompt_id!r}")
    path = PROMPTS_DIR / f"{prompt_id}.md"
    if not path.is_file():
        raise PromptError(f"no prompt file {path.relative_to(PROMPTS_DIR.parents[1])}")
    return _parse(path)


def render(prompt_id: str, **values) -> RenderedPrompt:
    """Render ``config/prompts/<prompt_id>.md`` with ``values``."""
    return load(prompt_id).render(**values)


def all_prompt_ids() -> list[str]:
    return sorted(p.stem for p in PROMPTS_DIR.glob("*.md"))


def plain(value):
    """``value`` with every ``str`` subclass (``RenderedPrompt``) turned into
    an exact ``str`` — lists, tuples and dicts recursively.

    Call it at EVERY boundary into a third-party SDK. Measured live on
    2026-11-13: google-genai silently DROPS a ``RenderedPrompt`` passed as
    ``system_instruction`` (4 prompt tokens instead of 12 — the model never
    saw its instructions) and answers ``400 Request has empty input`` when one
    is the user turn. A fake client accepts anything, so only a live call or
    an exact-type assertion (``type(x) is str``) catches it.
    """
    if isinstance(value, str):
        return str.__str__(value) if type(value) is not str else value
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, tuple):
        return tuple(plain(v) for v in value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    return value


def trace_fields(*texts) -> dict:
    """``prompt_id``/``prompt_sha`` for logging, from whichever text is a
    :class:`RenderedPrompt` (the system instruction first). Empty when none is
    — an un-migrated call site, which the inline-prompt ratchet test bounds."""
    ids, shas = [], []
    for text in texts:
        if isinstance(text, RenderedPrompt):
            ids.append(text.prompt_id)
            shas.append(text.short_hash)
    if not ids:
        return {}
    return {"prompt_id": "+".join(ids), "prompt_sha": "+".join(shas)}
