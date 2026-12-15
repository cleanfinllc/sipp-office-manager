"""Find AI prompt text that still lives in Python instead of ``config/prompts``.

Two detectors, because each misses what the other sees:

* **sink** — every call to an LLM entrypoint (``call_gemini_*``,
  ``LLMClient.generate_*``, langchain ``SystemMessage`` ...) has its prompt
  arguments traced back through local and module-level assignments, helper
  functions that ``return`` a string, ``.format``, ``+`` and f-strings. Literal
  instruction text found on that path is an inline prompt. A value produced by
  ``core.prompts.render`` (or ``load``) is the sanctioned source and ends the
  trace.
* **shape** — any long string literal that reads as model instructions ("You
  are ...", "Return JSON ...") anywhere in production code, which catches a
  prompt assembled somewhere the sink trace cannot follow (another module, a
  class attribute).

Both report ``path:line`` of the literal. Strings that look like prompts but
never reach a model (vendor e-mail bodies) are listed in the test's allow-list
with the reason.
"""
from __future__ import annotations

import ast
import re
import warnings
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PRODUCTION_DIRS = ("core", "agents", "modules", "dashboard", "scripts", "db")
PRODUCTION_FILES = ("office_manager.py", "scheduler.py", "deploy.py")

# Callables whose first two positional args (or system=/user=/prompt=) are
# prompt text.
LLM_ENTRYPOINTS = frozenset({
    "call_gemini_json", "call_gemini_text", "call_gemini_with_documents",
    "call_gemini_with_images", "call_gemini_json_with_usage",
    "_call_json", "_call_text", "_generate", "generate_text", "generate_json",
    "generate_structured", "generate_json_with_documents",
    "generate_json_with_images", "call_with_images", "call_with_documents",
    "extract_structured", "SystemMessage", "HumanMessage",
    "generate_content",
    # Injected model callables (the case agent passes ``llm=`` around).
    "llm", "default_llm", "decide_payload",
})
# A keyword with one of these names carries prompt text whatever the callee —
# including ``dict(system=..., user=...)`` later splatted into a model call.
ALWAYS_PROMPT_KWARGS = frozenset({"system", "system_prompt", "system_instruction"})
PROMPT_KWARGS = frozenset({"system", "user", "prompt", "system_prompt",
                           "user_prompt", "content", "contents",
                           "system_instruction", "instructions"})
SANCTIONED = frozenset({"render", "load", "system_prompt", "render_prompt"})

# Literal text this long on a prompt path is instructions, not glue. 25, not
# 60: "\nAsk for read-only tools only." (30) was appended to the case agent's
# system prompt in code and slipped under the first threshold.
MIN_SINK_CHARS = 25
MIN_SHAPE_CHARS = 150
SHAPE = re.compile(
    r"\b(?:You are|You will|You extract|You read|You classify|You match|"
    r"You review|You decide|You label|You triage|You map|You write|"
    r"You answer|You check|Return (?:only |ONLY )?(?:a |the )?JSON|"
    r"Respond (?:only )?with|Reply with|Return JSON|Output (?:only )?JSON|"
    r"Answer with|Classify this|Extract the following)", re.I)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    detector: str
    chars: int
    preview: str

    def key(self) -> str:
        return f"{self.path}:{self.line}"


def production_files() -> list[Path]:
    files = []
    for d in PRODUCTION_DIRS:
        files += sorted((ROOT / d).rglob("*.py"))
    files += [ROOT / f for f in PRODUCTION_FILES if (ROOT / f).exists()]
    return [f for f in files if "node_modules" not in f.parts
            and "tests" not in f.relative_to(ROOT).parts]


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


class _Module:
    def __init__(self, path: Path):
        self.path = path
        self.rel = path.relative_to(ROOT).as_posix()
        with warnings.catch_warnings():
            # Some legacy scripts carry invalid escapes; parsing is all we do.
            warnings.simplefilter("ignore", SyntaxWarning)
            self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.parents: dict[int, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parents[id(child)] = node
        self.functions: dict[str, ast.AST] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.setdefault(node.name, node)
        self.docstrings = set()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Module)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                    self.docstrings.add(id(first.value))

    def enclosing_function(self, node):
        cur = self.parents.get(id(node))
        while cur is not None and not isinstance(
                cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = self.parents.get(id(cur))
        return cur

    def assignments(self, name: str, scope) -> list[ast.AST]:
        values = []
        for body_owner in ([scope] if scope is not None else []) + [self.tree]:
            for node in ast.walk(body_owner):
                if body_owner is self.tree and scope is not None and \
                        self.enclosing_function(node) is not None:
                    continue
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == name:
                            values.append(node.value)
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    if isinstance(node.target, ast.Name) and node.target.id == name:
                        values.append(node.value)
                elif isinstance(node, ast.AugAssign):
                    if isinstance(node.target, ast.Name) and node.target.id == name:
                        values.append(node.value)
            if values:
                break
        return values


def _literals(mod: _Module, expr, scope, depth=0, seen=None) -> list[tuple[int, str]]:
    """(line, text) of literal pieces that flow into ``expr``."""
    if expr is None or depth > 6:
        return []
    seen = seen if seen is not None else set()
    if id(expr) in seen:
        return []
    seen.add(id(expr))
    out: list[tuple[int, str]] = []
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return [(expr.lineno, expr.value)]
    if isinstance(expr, ast.JoinedStr):
        text = "".join(v.value for v in expr.values
                       if isinstance(v, ast.Constant) and isinstance(v.value, str))
        out.append((expr.lineno, text))
        for v in expr.values:
            if isinstance(v, ast.FormattedValue):
                out += _literals(mod, v.value, scope, depth + 1, seen)
        return out
    if isinstance(expr, ast.BinOp):
        return (_literals(mod, expr.left, scope, depth + 1, seen)
                + _literals(mod, expr.right, scope, depth + 1, seen))
    if isinstance(expr, (ast.List, ast.Tuple)):
        for elt in expr.elts:
            out += _literals(mod, elt, scope, depth + 1, seen)
        return out
    if isinstance(expr, ast.IfExp):
        return (_literals(mod, expr.body, scope, depth + 1, seen)
                + _literals(mod, expr.orelse, scope, depth + 1, seen))
    if isinstance(expr, ast.Name):
        for value in mod.assignments(expr.id, scope):
            out += _literals(mod, value, scope, depth + 1, seen)
        return out
    if isinstance(expr, ast.Call):
        name = _call_name(expr)
        if name in SANCTIONED:
            return []
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in ("format", "join", "strip"):
            out += _literals(mod, expr.func.value, scope, depth + 1, seen)
            if expr.func.attr == "format":
                for kw in expr.keywords:
                    out += _literals(mod, kw.value, scope, depth + 1, seen)
            return out
        fn = mod.functions.get(name)
        if fn is not None:
            for node in ast.walk(fn):
                if isinstance(node, ast.Return):
                    out += _literals(mod, node.value, fn, depth + 1, seen)
        return out
    return out


def _prompt_args(call: ast.Call) -> list:
    name = _call_name(call)
    args = []
    if name not in LLM_ENTRYPOINTS:
        kws = [kw.value for kw in call.keywords if kw.arg in ALWAYS_PROMPT_KWARGS]
        if name == "dict" and kws:
            kws += [kw.value for kw in call.keywords if kw.arg == "user"]
        return kws
    if name in ("SystemMessage", "HumanMessage"):
        args += call.args[:1]
    elif name == "generate_content":
        pass
    else:
        args += call.args[:2]
    args += [kw.value for kw in call.keywords if kw.arg in PROMPT_KWARGS]
    return args


def scan_file(path: Path) -> list[Finding]:
    try:
        mod = _Module(path)
    except SyntaxError:
        return []
    found: dict[tuple[int, str], Finding] = {}

    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Dict):
            # {"system": ...} state dicts handed to a graph / model call
            scope = mod.enclosing_function(node)
            values = [v for k, v in zip(node.keys, node.values)
                      if isinstance(k, ast.Constant) and k.value in ALWAYS_PROMPT_KWARGS]
            for arg in values:
                for line, text in _literals(mod, arg, scope):
                    stripped = re.sub(r"\s+", " ", text).strip()
                    if len(stripped) >= MIN_SINK_CHARS:
                        found.setdefault((line, "sink"), Finding(
                            mod.rel, line, "sink", len(stripped), stripped[:70]))
        if isinstance(node, ast.Call):
            scope = mod.enclosing_function(node)
            for arg in _prompt_args(node):
                for line, text in _literals(mod, arg, scope):
                    stripped = re.sub(r"\s+", " ", text).strip()
                    if len(stripped) >= MIN_SINK_CHARS:
                        found.setdefault((line, "sink"), Finding(
                            mod.rel, line, "sink", len(stripped), stripped[:70]))

    for node in ast.walk(mod.tree):
        if id(node) in mod.docstrings:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value for v in node.values
                           if isinstance(v, ast.Constant) and isinstance(v.value, str))
        else:
            continue
        if len(text) >= MIN_SHAPE_CHARS and SHAPE.search(text):
            if not any(k[0] == node.lineno for k in found):
                found[(node.lineno, "shape")] = Finding(
                    mod.rel, node.lineno, "shape", len(text),
                    re.sub(r"\s+", " ", text).strip()[:70])
    return sorted(found.values(), key=lambda f: f.line)


def scan() -> list[Finding]:
    out = []
    for path in production_files():
        out += scan_file(path)
    return out


if __name__ == "__main__":
    for f in scan():
        print(f"{f.key()}\t{f.detector}\t{f.chars}\t{f.preview}")
