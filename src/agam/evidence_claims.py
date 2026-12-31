"""Bounded, read-only checks of one declared property or Python symbol."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tomllib
import warnings

_MISSING = object()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in result:
            raise ValueError("ambiguous_mapping")
        result[key] = value
    return result


def _yaml(text):
    # Standalone hooks need not have PyYAML. BaseLoader treats scalars as
    # text, never imports objects, and keeps keys like "on" unambiguous.
    try:
        import yaml
    except ImportError:
        raise ValueError("yaml_unavailable") from None

    class Plain(yaml.BaseLoader):
        def compose_node(self, parent, index):
            event = self.peek_event()
            if event.anchor or getattr(event, "tag", None):
                raise ValueError("unsupported_yaml")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            return _unique(self.construct_pairs(node, deep))

    try:
        return yaml.load(text, Loader=Plain)
    except yaml.YAMLError:
        raise ValueError("invalid_yaml") from None


def _symbol(text, name):
    names = name.split(".")
    if not all(part.isidentifier() for part in names):
        raise ValueError("invalid_symbol")
    with warnings.catch_warnings():
        # Python's parser can include source excerpts in diagnostics.
        warnings.simplefilter("ignore")
        scope = ast.parse(text)
    for part in names[:-1]:
        scope = next((node for node in scope.body if isinstance(node, ast.ClassDef) and node.name == part), None)
        if scope is None:
            return "absent"
    for node in scope.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == names[-1]:
            return "present"
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(target, ast.Name) and target.id == names[-1] for target in targets):
            return "present"
    return "absent"


def _select(content, selector):
    kind, _, key = selector.partition(":")
    if len(content) > (64 * 1024 if kind in {"python", "yaml"} else 1024 * 1024):
        raise ValueError("claim_too_large")
    text = content.decode("utf-8")
    try:
        if kind == "python":
            return _symbol(text, key)
        if not key.startswith("/") or re.search(r"~(?![01])", key):
            raise ValueError("invalid_pointer")
        if kind == "json":
            value = json.loads(text, object_pairs_hook=_unique)
        elif kind == "toml":
            value = tomllib.loads(text)
        elif kind == "yaml":
            value = _yaml(text)
        else:
            raise ValueError("unsupported_selector")
        for part in key[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict):
                value = value.get(part, _MISSING)
            elif isinstance(value, list) and re.fullmatch("0|[1-9][0-9]*", part) and int(part) < len(value):
                value = value[int(part)]
            else:
                return _MISSING
        if isinstance(value, (dict, list)):
            raise ValueError("expected_scalar")
        return value
    except (SyntaxError, OverflowError, TypeError, RecursionError):
        raise ValueError("unreadable_claim") from None


def _hash(value, textual):
    if not textual or not isinstance(value, str):
        value = json.dumps(value, allow_nan=False)
    return hashlib.sha256(value.encode()).hexdigest()


def capture(content, selector, expected):
    if (not isinstance(selector, str) or len(selector.encode()) > 256 or any(ord(c) < 32 for c in selector)
            or expected is not None and (not isinstance(expected, str) or len(expected.encode()) > 1024)):
        raise ValueError("invalid_claim")
    observed = _select(content, selector)
    if selector.startswith("python:") and expected not in (None, "present", "absent"):
        raise ValueError("invalid_expectation")
    if expected is None and observed is _MISSING:
        raise ValueError("missing_property")
    textual = expected is not None
    return {"selector": selector, "textual": textual, "expected_sha256": _hash(expected if textual else observed, textual)}


def verify(content, claim):
    if content is None:
        return "unknown"
    try:
        value = _select(content, claim["selector"])
        if value is _MISSING:
            return "contradicted"
        current = _hash(value, claim["textual"])
        return "verified" if current == claim["expected_sha256"] else "contradicted"
    except (TypeError, ValueError):
        return "unknown"
