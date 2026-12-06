"""AP-SEC-002 Cross-App FastAPI Security Regression & Defense-in-Depth Suite (`WB-01`)."""

from __future__ import annotations

import ast
import logging
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from tanukura_bento import TOKEN_HEADER, BentoEventBus, BentoRegistry, auth_headers
from tanukura_bento.auth import require_bento_token
from tanukura_bento.fastapi_kit import (
    LOOPBACK_ORIGIN_REGEX,
    _sanitize_allowed_host,
    _sanitize_allowed_origin,
    create_bento_router,
    is_allowed_loopback_host,
    loopback_allowed_hosts,
    loopback_allowed_origins,
)
from tanukura_bento.governance import BentoHubStore
from tanukura_bento.hub_api import DEFAULT_HUB_PORT, create_hub_app
from tanukura_bento.manifest import BentoAppManifest
from tanukura_bento.mcp_server import create_standalone_mcp_http_app

SUITE_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = SUITE_ROOT.parent

MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MUTATING_DECORATOR_ATTRS = frozenset({"post", "put", "patch", "delete"})
WILDCARD_ORIGIN_REGEXES = frozenset({"*", ".*", ".+", "^.*$", "^.+$"})

def _tool_repo(name: str) -> Path:
    consolidated = WORKSPACE_ROOT / "tanukura-tools" / name
    return consolidated if consolidated.is_dir() else WORKSPACE_ROOT / name


APP_SECURITY_TARGETS: list[tuple[str, Path, int, bool]] = [
    ("hub_api", SUITE_ROOT / "src" / "tanukura_bento" / "hub_api.py", 13, True),
    ("mcp_server", SUITE_ROOT / "src" / "tanukura_bento" / "mcp_server.py", 1, True),
    ("fastapi_kit", SUITE_ROOT / "src" / "tanukura_bento" / "fastapi_kit.py", 1, False),
    ("model-mapper", _tool_repo("model-mapper") / "src" / "model_mapper" / "api" / "app.py", 44, True),
    ("pr-proctor", _tool_repo("pr-proctor") / "src" / "pr_proctor" / "api.py", 23, True),
    ("stream-steward", _tool_repo("stream-steward") / "src" / "stream_steward" / "api.py", 8, True),
    ("vm-vanguard", _tool_repo("vm-vanguard") / "src" / "vm_vanguard" / "bento_bridge.py", 9, True),
    ("api-atlas", _tool_repo("api-atlas") / "src" / "api_atlas" / "app.py", 4, True),
]


_ADVERSARIAL_NON_LOOPBACK_ORIGINS: tuple[str, ...] = (
    "*",
    "null",
    "http://evil.com",
    "https://evil.com",
    "http://evil.com:8080",
    "http://evil.org",
    "https://attacker.io",
    "http://attacker.io:8080",
    "http://example.com",
    "https://127.0.0.1.evil.com",
    "http://127.0.0.1.evil.com:8080",
    "https://127.0.0.1.attacker.io",
    "http://127.0.0.1.attacker.io:8080",
    "http://localhost.evil.com",
    "https://localhost.evil.com:3000",
    "https://localhost.attacker.org",
    "http://localhost.attacker.org:8080",
    "http://evil-localhost.com",
    "http://localhost-attacker.io",
    "http://127.0.0.2",
    "http://10.0.0.1",
    "http://192.168.1.1",
    "http://0.0.0.0:8760",
    "http://[::]:8760",
    "http://127.0.0.1@evil.com",
    "http://127.0.0.1@attacker.io",
    "http://user@127.0.0.1",
    "http://127.0.0.1/evil",
    "http://localhost/evil",
    "http://127.0.0.1:8080/path",
    "https://[::1].evil.com",
    "javascript:alert(1)",
    "ftp://127.0.0.1",
    "http://127x0x0x1",
    "http://localhost:8080evil",
    "http://[::1]:8080/foo",
)
_UNANCHORED_ORIGIN_PROBES: tuple[str, ...] = (
    "https://evil.com/?next=http://127.0.0.1:8080",
    "https://evil.com/?next=http://127.0.0.1",
    "https://evil.com/?next=http://localhost:8080",
    "https://evil.com/?next=http://localhost",
    "https://evil.com/?next=http://[::1]:8080",
    "https://evil.com/?next=http://[::1]",
)

_ALLOWED_LOOPBACK_HOST_TOKENS = frozenset({r"127\.0\.0\.1", "localhost", r"\[::1\]"})
_DOT_TRAP_LOOPBACK_RE = re.compile(r"(?:localhost|127\\\.0\\\.0\\\.1|\\\[::1\\\])(?:\\\.|\.)")
_SCHEME_PREFIX_RE = re.compile(r"^(?:\((?:\?:)?(?:https\??|http)://\)|(?:https\??|http)://)")
_PORT_SUFFIX_RE = re.compile(
    r"(?:\((?:\?:)?:(?:\\d(?:\{\d+(?:,\d*)?\}|\+)?|\[0-9\](?:\{\d+(?:,\d*)?\}|\+)?|\d{1,5})\)\??"
    r"|:(?:\\d(?:\{\d+(?:,\d*)?\}|\+)?|\[0-9\](?:\{\d+(?:,\d*)?\}|\+)?|\d{1,5}))$"
)


def _is_safe_loopback_origin_regex(pattern: str) -> bool:
    """Return True iff `pattern` is structurally anchored to loopback hosts and rejects non-loopback probes."""
    stripped = pattern.strip()
    if not stripped or stripped in WILDCARD_ORIGIN_REGEXES:
        return False
    if not (stripped.startswith("^") and stripped.endswith("$")):
        return False
    if _DOT_TRAP_LOOPBACK_RE.search(stripped):
        return False
    if not any(host_tok in pattern for host_tok in _ALLOWED_LOOPBACK_HOST_TOKENS):
        return False
    try:
        compiled = re.compile(pattern)
    except re.error:
        return False
    for bad_origin in _ADVERSARIAL_NON_LOOPBACK_ORIGINS:
        if compiled.match(bad_origin) is not None:
            return False
    for probe in _UNANCHORED_ORIGIN_PROBES:
        if compiled.search(probe) is not None:
            return False

    body = stripped[1:-1]
    scheme_match = _SCHEME_PREFIX_RE.match(body)
    if scheme_match is None:
        return False
    rest = body[scheme_match.end() :]
    port_match = _PORT_SUFFIX_RE.search(rest)
    host_expr = rest[: port_match.start()] if port_match is not None else rest
    if host_expr.startswith("(?:") and host_expr.endswith(")"):
        host_expr = host_expr[3:-1]
    elif host_expr.startswith("(") and host_expr.endswith(")"):
        host_expr = host_expr[1:-1]
    if not host_expr:
        return False
    host_parts = host_expr.split("|")
    if not all(part in _ALLOWED_LOOPBACK_HOST_TOKENS for part in host_parts):
        return False
    return True


def _is_named_call(node: ast.AST, target_name: str) -> bool:
    if isinstance(node, ast.Name):
        return node.id == target_name
    if isinstance(node, ast.Attribute):
        return node.attr == target_name
    return False


def _iter_scope_nodes(stmts: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield AST nodes within the current lexical scope without entering nested defs/classes/lambdas."""
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append(child)


def _eval_const_truthiness(expr: ast.AST) -> bool | None:
    """Return True/False when `expr` has a statically known constant truthiness, else None."""
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        inner = _eval_const_truthiness(expr.operand)
        return None if inner is None else (not inner)
    if isinstance(expr, ast.BoolOp) and expr.values:
        vals = [_eval_const_truthiness(v) for v in expr.values]
        if isinstance(expr.op, ast.And):
            if any(v is False for v in vals):
                return False
            if all(v is True for v in vals):
                return True
        elif isinstance(expr.op, ast.Or):
            if any(v is True for v in vals):
                return True
            if all(v is False for v in vals):
                return False
    return None


@dataclass
class _ScopeInfo:
    bindings: dict[str, list[ast.AST]] = field(default_factory=dict)
    cors_class_names: set[str] = field(default_factory=lambda: {"CORSMiddleware"})
    cors_module_names: set[str] = field(default_factory=set)
    apirouter_names: set[str] = field(default_factory=lambda: {"APIRouter"})
    imported_loopback_regex_names: set[str] = field(default_factory=set)
    imported_require_bento_token_names: set[str] = field(default_factory=set)
    protected_routers: set[str] = field(default_factory=set)
    unprotected_routers: set[str] = field(default_factory=set)
    included_with_auth: set[str] = field(default_factory=set)
    included_without_auth: set[str] = field(default_factory=set)
    local_verify_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)


def _resolve_exprs(
    node: ast.AST,
    scope_stack: list[_ScopeInfo],
    seen: frozenset[tuple[int, str]] = frozenset(),
) -> list[ast.AST]:
    if isinstance(node, ast.Name):
        for scope in reversed(scope_stack):
            if node.id in scope.bindings:
                key = (id(scope), node.id)
                if key in seen:
                    return [node]
                next_seen = seen | {key}
                resolved: list[ast.AST] = []
                for bound in scope.bindings[node.id]:
                    resolved.extend(_resolve_exprs(bound, scope_stack, next_seen))
                return resolved or [node]
            if node.id in scope.imported_loopback_regex_names:
                return [ast.Constant(value=LOOPBACK_ORIGIN_REGEX)]
        return [node]
    if isinstance(node, ast.IfExp):
        truth = _eval_const_truthiness(node.test)
        if truth is True:
            return _resolve_exprs(node.body, scope_stack, seen)
        if truth is False:
            return _resolve_exprs(node.orelse, scope_stack, seen)
        return _resolve_exprs(node.body, scope_stack, seen) + _resolve_exprs(node.orelse, scope_stack, seen)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        lefts = _resolve_exprs(node.left, scope_stack, seen)
        rights = _resolve_exprs(node.right, scope_stack, seen)
        if all(isinstance(x, ast.Constant) and isinstance(x.value, str) for x in lefts) and all(
            isinstance(y, ast.Constant) and isinstance(y.value, str) for y in rights
        ):
            return [
                ast.Constant(value=f"{x.value}{y.value}")
                for x in lefts
                for y in rights
                if isinstance(x, ast.Constant) and isinstance(y, ast.Constant)
            ]
        if all(isinstance(x, (ast.List, ast.Tuple, ast.Set)) for x in lefts) and all(
            isinstance(y, (ast.List, ast.Tuple, ast.Set)) for y in rights
        ):
            combined_elts: list[ast.expr] = []
            for x in lefts:
                if isinstance(x, (ast.List, ast.Tuple, ast.Set)):
                    combined_elts.extend(x.elts)
            for y in rights:
                if isinstance(y, (ast.List, ast.Tuple, ast.Set)):
                    combined_elts.extend(y.elts)
            return [ast.List(elts=combined_elts, ctx=ast.Load())]
        return lefts + rights
    return [node]


def _contains_depends_require_bento_token(
    node: ast.AST,
    scope_stack: list[_ScopeInfo] | None = None,
    seen: frozenset[tuple[int, str]] = frozenset(),
) -> bool:
    if isinstance(node, ast.IfExp):
        truth = _eval_const_truthiness(node.test)
        if truth is True:
            return _contains_depends_require_bento_token(node.body, scope_stack, seen)
        if truth is False:
            return _contains_depends_require_bento_token(node.orelse, scope_stack, seen)
        return _contains_depends_require_bento_token(
            node.body, scope_stack, seen
        ) and _contains_depends_require_bento_token(node.orelse, scope_stack, seen)

    if isinstance(node, ast.Name) and scope_stack is not None:
        for scope in reversed(scope_stack):
            if node.id in scope.bindings:
                key = (id(scope), node.id)
                if key in seen:
                    return False
                next_seen = seen | {key}
                return any(
                    _contains_depends_require_bento_token(bound, scope_stack, next_seen)
                    for bound in scope.bindings[node.id]
                )
        return False

    if isinstance(node, ast.Call) and _is_named_call(node.func, "Depends"):
        if node.args and _is_named_call(node.args[0], "require_bento_token"):
            return True
        for kw in node.keywords:
            if kw.arg == "dependency" and _is_named_call(kw.value, "require_bento_token"):
                return True
        return False

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return False

    return any(
        _contains_depends_require_bento_token(child, scope_stack, seen)
        for child in ast.iter_child_nodes(node)
    )


def _is_apirouter_call(call: ast.Call, scope_stack: list[_ScopeInfo]) -> bool:
    for resolved in _resolve_exprs(call.func, scope_stack):
        if isinstance(resolved, ast.Name) and any(resolved.id in s.apirouter_names for s in scope_stack):
            return True
        if isinstance(resolved, ast.Attribute) and resolved.attr == "APIRouter":
            return True
    return False


def _call_has_dependencies_require_bento_token(call: ast.Call, scope_stack: list[_ScopeInfo]) -> bool:
    for kw in call.keywords:
        if kw.arg == "dependencies" and _contains_depends_require_bento_token(kw.value, scope_stack):
            return True
    return False


def _build_scope_info(stmts: list[ast.stmt], parent_stack: list[_ScopeInfo]) -> _ScopeInfo:
    scope = _ScopeInfo()
    temp_stack = [*parent_stack, scope]

    for node in _iter_scope_nodes(stmts):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod in {"fastapi.middleware.cors", "starlette.middleware.cors"}:
                for alias in node.names:
                    if alias.name == "CORSMiddleware":
                        scope.cors_class_names.add(alias.asname or alias.name)
            elif mod in {"fastapi.middleware", "starlette.middleware"}:
                for alias in node.names:
                    if alias.name == "cors":
                        scope.cors_module_names.add(alias.asname or alias.name)
            elif mod in {"fastapi", "fastapi.routing", "starlette.routing"}:
                for alias in node.names:
                    if alias.name == "APIRouter":
                        scope.apirouter_names.add(alias.asname or alias.name)
            elif mod == "tanukura_bento.fastapi_kit":
                for alias in node.names:
                    if alias.name == "LOOPBACK_ORIGIN_REGEX":
                        scope.imported_loopback_regex_names.add(alias.asname or alias.name)
            if mod == "tanukura_bento" or mod.startswith("tanukura_bento."):
                for alias in node.names:
                    if alias.name == "require_bento_token":
                        scope.imported_require_bento_token_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"fastapi.middleware.cors", "starlette.middleware.cors"} and alias.asname:
                    scope.cors_module_names.add(alias.asname)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    scope.bindings.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            scope.bindings.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and isinstance(node.op, ast.Add):
            existing = scope.bindings.get(node.target.id, [])
            if existing:
                scope.bindings[node.target.id] = [
                    ast.BinOp(left=prev, op=ast.Add(), right=node.value) for prev in existing
                ]
            else:
                scope.bindings.setdefault(node.target.id, []).append(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.attr in {"append", "extend"}
            and len(node.args) == 1
        ):
            var_name = node.func.value.id
            arg_expr = node.args[0]
            appended_expr: ast.expr = (
                ast.List(elts=[arg_expr], ctx=ast.Load()) if node.func.attr == "append" else arg_expr
            )
            target_scope: _ScopeInfo | None = None
            if var_name in scope.bindings:
                target_scope = scope
            else:
                for parent in reversed(parent_stack):
                    if var_name in parent.bindings:
                        target_scope = parent
                        break
            if target_scope is None:
                target_scope = scope
            existing = target_scope.bindings.get(var_name, [])
            if existing:
                target_scope.bindings[var_name] = [
                    ast.BinOp(left=prev, op=ast.Add(), right=appended_expr) for prev in existing
                ]
            else:
                target_scope.bindings.setdefault(var_name, []).append(appended_expr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope.local_funcs[node.name] = node
            if node.name == "verify_bento_token":
                scope.local_verify_funcs[node.name] = node

    # Resolve APIRouter(...) assignments and include_router(...) calls in this scope
    for node in _iter_scope_nodes(stmts):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and _is_apirouter_call(node.value, temp_stack):
            has_auth = _call_has_dependencies_require_bento_token(node.value, temp_stack)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if has_auth:
                        scope.protected_routers.add(target.id)
                    else:
                        scope.unprotected_routers.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Call)
            and _is_apirouter_call(node.value, temp_stack)
        ):
            if _call_has_dependencies_require_bento_token(node.value, temp_stack):
                scope.protected_routers.add(node.target.id)
            else:
                scope.unprotected_routers.add(node.target.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "include_router":
            router_arg: ast.AST | None = node.args[0] if node.args else None
            if router_arg is None:
                for kw in node.keywords:
                    if kw.arg == "router":
                        router_arg = kw.value
                        break
            if isinstance(router_arg, ast.Name):
                if _call_has_dependencies_require_bento_token(node, temp_stack):
                    scope.included_with_auth.add(router_arg.id)
                else:
                    scope.included_without_auth.add(router_arg.id)

    return scope


def _is_router_protected_in_scope(router_name: str, scope_stack: list[_ScopeInfo]) -> bool:
    for scope in reversed(scope_stack):
        if router_name in scope.unprotected_routers:
            # Router itself was constructed without dependencies=[Depends(require_bento_token)];
            # check if every include_router call for it attaches the dependency.
            included_with = any(router_name in s.included_with_auth for s in scope_stack)
            included_without = any(router_name in s.included_without_auth for s in scope_stack)
            return included_with and not included_without
        if router_name in scope.protected_routers:
            return True
    included_with = any(router_name in s.included_with_auth for s in scope_stack)
    included_without = any(router_name in s.included_without_auth for s in scope_stack)
    return included_with and not included_without


def _extract_methods_from_route_call(
    call: ast.Call,
    *,
    is_add_route: bool,
    is_add_api_route: bool,
    scope_stack: list[_ScopeInfo] | None = None,
) -> tuple[bool, set[str] | None]:
    """Return (has_methods_arg, extracted_uppercase_methods_or_None)."""
    methods_node: ast.AST | None = None
    for kw in call.keywords:
        if kw.arg == "methods":
            methods_node = kw.value
            break
    if methods_node is None:
        if is_add_route and len(call.args) >= 3:
            methods_node = call.args[2]
        elif not is_add_route and not is_add_api_route and len(call.args) >= 2:
            methods_node = call.args[1]
    if methods_node is None:
        return False, None

    candidates = _resolve_exprs(methods_node, scope_stack) if scope_stack is not None else [methods_node]
    extracted: set[str] = set()
    for cand in candidates:
        if not isinstance(cand, (ast.List, ast.Tuple, ast.Set)):
            return True, None
        for elt in cand.elts:
            elt_resolved = _resolve_exprs(elt, scope_stack) if scope_stack is not None else [elt]
            for item in elt_resolved:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    extracted.add(item.value.upper())
                else:
                    return True, None
    return True, extracted


def _is_mutating_route_call(call: ast.Call, scope_stack: list[_ScopeInfo] | None = None) -> bool:
    if not isinstance(call.func, ast.Attribute):
        return False
    attr = call.func.attr
    if attr in MUTATING_DECORATOR_ATTRS:
        return True
    if attr in {"api_route", "add_api_route"}:
        _, methods = _extract_methods_from_route_call(
            call,
            is_add_route=False,
            is_add_api_route=(attr == "add_api_route"),
            scope_stack=scope_stack,
        )
        if methods is None:
            return True
        return bool(methods & MUTATING_HTTP_METHODS)
    if attr in {"route", "add_route"}:
        has_arg, methods = _extract_methods_from_route_call(
            call,
            is_add_route=(attr == "add_route"),
            is_add_api_route=False,
            scope_stack=scope_stack,
        )
        if not has_arg:
            # Starlette Route / @app.route without `methods=` defaults to GET/HEAD only.
            return False
        if methods is None:
            return True
        return bool(methods & MUTATING_HTTP_METHODS)
    return False


def _route_has_token_dependency(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    decorator: ast.Call,
    scope_stack: list[_ScopeInfo],
) -> bool:
    if isinstance(decorator.func, ast.Attribute) and isinstance(decorator.func.value, ast.Name):
        if _is_router_protected_in_scope(decorator.func.value.id, scope_stack):
            return True
    for kw in decorator.keywords:
        if kw.arg == "dependencies" and _contains_depends_require_bento_token(kw.value, scope_stack):
            return True
    for default in func_node.args.defaults:
        if _contains_depends_require_bento_token(default, scope_stack):
            return True
    for kw_default in func_node.args.kw_defaults:
        if kw_default is not None and _contains_depends_require_bento_token(kw_default, scope_stack):
            return True
    all_args = [
        *func_node.args.posonlyargs,
        *func_node.args.args,
        *func_node.args.kwonlyargs,
    ]
    for arg in all_args:
        if arg.annotation is not None and _contains_depends_require_bento_token(arg.annotation, scope_stack):
            return True
    return False


def _add_api_route_has_token_dependency(call: ast.Call, scope_stack: list[_ScopeInfo]) -> bool:
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        if _is_router_protected_in_scope(call.func.value.id, scope_stack):
            return True
    for kw in call.keywords:
        if kw.arg == "dependencies" and _contains_depends_require_bento_token(kw.value, scope_stack):
            return True
    return False


def _is_cors_middleware_expr(node: ast.AST, scope_stack: list[_ScopeInfo]) -> bool:
    for resolved in _resolve_exprs(node, scope_stack):
        if isinstance(resolved, ast.Name) and any(resolved.id in s.cors_class_names for s in scope_stack):
            return True
        if isinstance(resolved, ast.Attribute):
            if resolved.attr == "CORSMiddleware":
                return True
            if isinstance(resolved.value, ast.Name) and any(
                resolved.value.id in s.cors_module_names for s in scope_stack
            ) and resolved.attr == "CORSMiddleware":
                return True
    if isinstance(node, ast.Name) and any(node.id in s.cors_class_names for s in scope_stack):
        return True
    return False


def _contains_wildcard_origin(
    node: ast.AST,
    scope_stack: list[_ScopeInfo],
    seen: frozenset[int] = frozenset(),
) -> bool:
    for resolved in _resolve_exprs(node, scope_stack):
        if id(resolved) in seen:
            continue
        next_seen = seen | {id(resolved)}
        if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str):
            if "*" in resolved.value:
                return True
        elif isinstance(resolved, (ast.List, ast.Tuple, ast.Set)):
            if any(_contains_wildcard_origin(elt, scope_stack, next_seen) for elt in resolved.elts):
                return True
    return False


def _resolve_joined_str(node: ast.JoinedStr, scope_stack: list[_ScopeInfo]) -> str | None:
    """Resolve an f-string to a static string iff every interpolated value resolves to a constant."""
    parts: list[str] = []
    for item in node.values:
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            parts.append(item.value)
        elif isinstance(item, ast.FormattedValue):
            if item.conversion != -1 or item.format_spec is not None:
                return None
            resolved = _resolve_exprs(item.value, scope_stack)
            if len(resolved) != 1 or not isinstance(resolved[0], ast.Constant):
                return None
            val = resolved[0].value
            if not isinstance(val, (str, int)):
                return None
            parts.append(str(val))
        else:
            return None
    return "".join(parts)


def _find_permissive_origin_regexes(node: ast.AST, scope_stack: list[_ScopeInfo]) -> list[str]:
    bad: list[str] = []
    for resolved in _resolve_exprs(node, scope_stack):
        if isinstance(resolved, ast.Constant):
            if resolved.value is None:
                continue
            if isinstance(resolved.value, str):
                if not _is_safe_loopback_origin_regex(resolved.value):
                    bad.append(resolved.value)
            else:
                bad.append(repr(resolved.value))
        elif isinstance(resolved, ast.JoinedStr):
            static_val = _resolve_joined_str(resolved, scope_stack)
            if static_val is None:
                bad.append(ast.unparse(resolved))
            elif not _is_safe_loopback_origin_regex(static_val):
                bad.append(static_val)
        else:
            bad.append(ast.unparse(resolved))
    return bad


def _is_http_middleware_decorator(decorator: ast.AST) -> bool:
    if not isinstance(decorator, ast.Call):
        return False
    if not isinstance(decorator.func, ast.Attribute) or decorator.func.attr != "middleware":
        return False
    if decorator.args:
        arg0 = decorator.args[0]
        return isinstance(arg0, ast.Constant) and arg0.value == "http"
    for kw in decorator.keywords:
        if kw.arg == "middleware_type" and isinstance(kw.value, ast.Constant) and kw.value.value == "http":
            return True
    return False


def _expr_has_403_status(
    expr: ast.AST,
    local_bindings: dict[str, list[ast.AST]],
    seen: frozenset[str] = frozenset(),
) -> bool:
    if isinstance(expr, ast.Name):
        if expr.id in {"HTTP_403_FORBIDDEN"}:
            return True
        if expr.id in local_bindings and expr.id not in seen:
            return any(_expr_has_403_status(bound, local_bindings, seen | {expr.id}) for bound in local_bindings[expr.id])
        return False
    if isinstance(expr, ast.Constant):
        return expr.value == 403
    if isinstance(expr, ast.Attribute):
        return expr.attr == "HTTP_403_FORBIDDEN"
    if isinstance(expr, ast.Call):
        for kw in expr.keywords:
            if kw.arg == "status_code" and _expr_has_403_status(kw.value, local_bindings, seen):
                return True
        for arg in expr.args:
            if _expr_has_403_status(arg, local_bindings, seen):
                return True
    return False


def _collect_reachable_stmts(stmts: list[ast.stmt]) -> tuple[list[ast.stmt], bool]:
    """Return (reachable_stmts, always_exits), pruning constant dead branches and post-return/raise code."""
    collected: list[ast.stmt] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            collected.append(stmt)
            continue
        if isinstance(stmt, (ast.Return, ast.Raise)):
            collected.append(stmt)
            return collected, True
        if isinstance(stmt, ast.If):
            truth = _eval_const_truthiness(stmt.test)
            if truth is True:
                body_stmts, body_exits = _collect_reachable_stmts(stmt.body)
                collected.extend(body_stmts)
                if body_exits:
                    return collected, True
            elif truth is False:
                else_stmts, else_exits = _collect_reachable_stmts(stmt.orelse)
                collected.extend(else_stmts)
                if else_exits:
                    return collected, True
            else:
                collected.append(stmt)
                body_stmts, body_exits = _collect_reachable_stmts(stmt.body)
                else_stmts, else_exits = _collect_reachable_stmts(stmt.orelse)
                collected.extend(body_stmts)
                collected.extend(else_stmts)
                if body_exits and else_exits:
                    return collected, True
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            truth = _eval_const_truthiness(stmt.test) if isinstance(stmt, ast.While) else None
            if truth is False:
                else_stmts, else_exits = _collect_reachable_stmts(stmt.orelse)
                collected.extend(else_stmts)
                if else_exits:
                    return collected, True
            else:
                collected.append(stmt)
                body_stmts, _ = _collect_reachable_stmts(stmt.body)
                else_stmts, _ = _collect_reachable_stmts(stmt.orelse)
                collected.extend(body_stmts)
                collected.extend(else_stmts)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            collected.append(stmt)
            body_stmts, body_exits = _collect_reachable_stmts(stmt.body)
            collected.extend(body_stmts)
            if body_exits:
                return collected, True
        elif isinstance(stmt, ast.Try):
            collected.append(stmt)
            body_stmts, body_exits = _collect_reachable_stmts(stmt.body)
            collected.extend(body_stmts)
            all_handlers_exit = True
            for handler in stmt.handlers:
                h_stmts, h_exits = _collect_reachable_stmts(handler.body)
                collected.extend(h_stmts)
                if not h_exits:
                    all_handlers_exit = False
            else_stmts, else_exits = _collect_reachable_stmts(stmt.orelse)
            fin_stmts, fin_exits = _collect_reachable_stmts(stmt.finalbody)
            collected.extend(else_stmts)
            collected.extend(fin_stmts)
            if fin_exits or (body_exits and (not stmt.handlers or all_handlers_exit) and (not stmt.orelse or else_exits)):
                return collected, True
        else:
            collected.append(stmt)
    return collected, False


def _iter_reachable_stmts(stmts: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield reachable statements in `stmts`, pruning constant dead branches and post-return/raise code."""
    reachable, _ = _collect_reachable_stmts(stmts)
    return iter(reachable)


def _iter_stmt_expressions(stmt: ast.stmt) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `stmt` without descending into nested blocks or suites."""
    if isinstance(stmt, ast.If):
        roots: list[ast.AST] = [stmt.test]
    elif isinstance(stmt, ast.While):
        roots = [stmt.test]
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        roots = [stmt.target, stmt.iter]
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        roots = list(stmt.items)
    elif isinstance(stmt, ast.Try):
        roots = [h.type for h in stmt.handlers if h.type is not None]
    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    else:
        roots = [stmt]

    stack: list[ast.AST] = list(reversed(roots))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append(child)


def _looks_like_host_pin_middleware(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    reads_host_header = False
    checks_allowlist = False
    returns_or_raises_403 = False

    reachable_stmts = list(_iter_reachable_stmts(func_node.body))
    local_bindings: dict[str, list[ast.AST]] = {}
    for stmt in reachable_stmts:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    local_bindings.setdefault(target.id, []).append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            local_bindings.setdefault(stmt.target.id, []).append(stmt.value)

    for stmt in reachable_stmts:
        for node in _iter_stmt_expressions(stmt):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lower() == "host":
                reads_host_header = True
            elif isinstance(node, ast.Name) and node.id in {
                "pinned_hosts",
                "is_allowed_loopback_host",
                "_allowed_hosts",
                "loopback_allowed_hosts",
                "allowed_hosts",
            }:
                checks_allowlist = True
            elif isinstance(node, ast.Call) and _is_named_call(node.func, "is_allowed_loopback_host"):
                checks_allowlist = True
            elif isinstance(node, ast.Return) and node.value is not None:
                if _expr_has_403_status(node.value, local_bindings):
                    returns_or_raises_403 = True
            elif isinstance(node, ast.Raise) and node.exc is not None:
                if _expr_has_403_status(node.exc, local_bindings):
                    returns_or_raises_403 = True

    return reads_host_header and checks_allowlist and returns_or_raises_403


def _is_real_compare_digest_call(
    call: ast.Call,
    local_bindings: dict[str, list[ast.AST]],
) -> bool:
    if not _is_named_call(call.func, "compare_digest"):
        return False
    args: list[ast.AST] = list(call.args)
    for kw in call.keywords:
        if kw.value is not None:
            args.append(kw.value)
    if len(args) < 2:
        return False

    def _resolves_to_constant(expr: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.Name) and expr.id in local_bindings and expr.id not in seen:
            bound = local_bindings[expr.id]
            return bool(bound) and all(_resolves_to_constant(b, seen | {expr.id}) for b in bound)
        return False

    return not (_resolves_to_constant(args[0]) and _resolves_to_constant(args[1]))


def _func_calls_compare_digest(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    reachable_stmts = list(_iter_reachable_stmts(func_node.body))
    local_bindings: dict[str, list[ast.AST]] = {}
    for stmt in reachable_stmts:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    local_bindings.setdefault(target.id, []).append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            local_bindings.setdefault(stmt.target.id, []).append(stmt.value)
    for stmt in reachable_stmts:
        for node in _iter_stmt_expressions(stmt):
            if isinstance(node, ast.Call) and _is_real_compare_digest_call(node, local_bindings):
                return True
    return False


def _verify_local_require_bento_token(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    scope_stack: list[_ScopeInfo],
) -> bool:
    """Verify a local `require_bento_token` definition performs real hmac/verify check and raises 403."""
    has_real_check = False
    has_403_raise = False
    reachable_stmts = list(_iter_reachable_stmts(func_node.body))
    local_bindings: dict[str, list[ast.AST]] = {}
    for stmt in reachable_stmts:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    local_bindings.setdefault(target.id, []).append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            local_bindings.setdefault(stmt.target.id, []).append(stmt.value)

    for stmt in reachable_stmts:
        for node in _iter_stmt_expressions(stmt):
            if isinstance(node, ast.Call):
                if _is_real_compare_digest_call(node, local_bindings):
                    has_real_check = True
                elif _is_named_call(node.func, "verify_bento_token"):
                    local_verify: ast.FunctionDef | ast.AsyncFunctionDef | None = None
                    for scope in reversed(scope_stack):
                        if "verify_bento_token" in scope.local_verify_funcs:
                            local_verify = scope.local_verify_funcs["verify_bento_token"]
                            break
                    if local_verify is None or _func_calls_compare_digest(local_verify):
                        has_real_check = True
            elif isinstance(node, ast.Raise) and node.exc is not None:
                if _expr_has_403_status(node.exc, local_bindings):
                    has_403_raise = True

    return has_real_check and has_403_raise


def _validate_require_bento_token_rhs(
    value: ast.AST,
    scope_stack: list[_ScopeInfo],
    seen: frozenset[str] = frozenset(),
) -> bool:
    """Return True iff an assignment RHS to `require_bento_token` resolves to a verified verifier."""
    if isinstance(value, ast.Name):
        for scope in reversed(scope_stack):
            if value.id in scope.local_funcs:
                return _verify_local_require_bento_token(scope.local_funcs[value.id], scope_stack)
            if value.id in scope.imported_require_bento_token_names and not any(
                value.id in sc.bindings for sc in scope_stack if value.id != "require_bento_token"
            ):
                return True
            if value.id in scope.bindings and value.id != "require_bento_token" and value.id not in seen:
                bound = scope.bindings[value.id]
                return bool(bound) and all(
                    _validate_require_bento_token_rhs(b, scope_stack, seen | {value.id}) for b in bound
                )
        return False
    return False


def _lookup_local_func(
    name: str,
    scope_stack: list[_ScopeInfo],
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    for scope in reversed(scope_stack):
        if name in scope.local_funcs:
            return scope.local_funcs[name]
    return None


def _functional_route_has_token_dependency(
    outer_call: ast.Call,
    route_call: ast.Call,
    scope_stack: list[_ScopeInfo],
) -> bool:
    if _add_api_route_has_token_dependency(route_call, scope_stack):
        return True
    handler_arg: ast.AST | None = outer_call.args[0] if outer_call.args else None
    if handler_arg is None:
        for kw in outer_call.keywords:
            if kw.arg == "func":
                handler_arg = kw.value
                break
    if isinstance(handler_arg, ast.Name):
        handler_fn = _lookup_local_func(handler_arg.id, scope_stack)
        if handler_fn is not None:
            return _route_has_token_dependency(handler_fn, route_call, scope_stack)
    elif isinstance(handler_arg, ast.Lambda):
        for default in handler_arg.args.defaults:
            if _contains_depends_require_bento_token(default, scope_stack):
                return True
        for kw_default in handler_arg.args.kw_defaults:
            if kw_default is not None and _contains_depends_require_bento_token(kw_default, scope_stack):
                return True
    return False


def count_mutating_routes(source: str) -> int:
    """Count mutating FastAPI/Starlette routes (`POST`/`PUT`/`PATCH`/`DELETE`/`api_route`/`add_api_route`/`route`/`add_route`)."""
    tree = ast.parse(source)
    count = 0

    def _visit_block(stmts: list[ast.stmt], parent_stack: list[_ScopeInfo]) -> None:
        nonlocal count
        scope = _build_scope_info(stmts, parent_stack)
        stack = [*parent_stack, scope]
        for node in _iter_scope_nodes(stmts):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and _is_mutating_route_call(dec, stack):
                        count += 1
                _visit_block(node.body, stack)
            elif isinstance(node, ast.ClassDef):
                _visit_block(node.body, stack)
            elif isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"add_api_route", "add_route"}
                    and _is_mutating_route_call(node, stack)
                ):
                    count += 1
                elif isinstance(node.func, ast.Call) and _is_mutating_route_call(node.func, stack):
                    count += 1

    _visit_block(tree.body, [])
    return count


def analyze_fastapi_security(
    source: str,
    *,
    filename: str = "<snippet>",
    require_host_pin_and_cors: bool = True,
) -> list[str]:
    """Static AST security analyzer enforcing AP-SEC-002 across FastAPI modules."""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []

    cors_linenos: list[int] = []
    host_pin_linenos: list[int] = []

    def _check_cors_kw(name: str, value: ast.AST, lineno: int, scope_stack: list[_ScopeInfo]) -> None:
        if name == "allow_origins" and _contains_wildcard_origin(value, scope_stack):
            violations.append(f"{filename}:{lineno}: CORSMiddleware allow_origins contains '*'")
        elif name == "allow_origin_regex":
            for bad_regex in _find_permissive_origin_regexes(value, scope_stack):
                violations.append(
                    f"{filename}:{lineno}: CORSMiddleware allow_origin_regex is wildcard or permissive ({bad_regex!r})"
                )

    def _visit_block(stmts: list[ast.stmt], parent_stack: list[_ScopeInfo]) -> None:
        scope = _build_scope_info(stmts, parent_stack)
        stack = [*parent_stack, scope]

        for node in _iter_scope_nodes(stmts):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "require_bento_token" and not _verify_local_require_bento_token(node, stack):
                    violations.append(
                        f"{filename}:{node.lineno}: local `require_bento_token` definition lacks real token verification and 403 HTTPException"
                    )
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and _is_mutating_route_call(dec, stack):
                        if isinstance(dec.func, ast.Attribute) and dec.func.attr == "route":
                            violations.append(
                                f"{filename}:{dec.lineno}: Starlette route `{node.name}` missing Depends(require_bento_token)"
                            )
                        elif not _route_has_token_dependency(node, dec, stack):
                            violations.append(
                                f"{filename}:{dec.lineno}: mutating route `{node.name}` missing Depends(require_bento_token)"
                            )
                    elif _is_http_middleware_decorator(dec) and _looks_like_host_pin_middleware(node):
                        host_pin_linenos.append(dec.lineno)
                _visit_block(node.body, stack)

            elif isinstance(node, ast.ClassDef):
                _visit_block(node.body, stack)

            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr == "add_api_route" and _is_mutating_route_call(node, stack):
                    if not _add_api_route_has_token_dependency(node, stack):
                        violations.append(
                            f"{filename}:{node.lineno}: add_api_route mutating route missing Depends(require_bento_token)"
                        )
                elif attr == "add_route" and _is_mutating_route_call(node, stack):
                    violations.append(
                        f"{filename}:{node.lineno}: Starlette add_route mutating route lacks FastAPI Depends(require_bento_token)"
                    )
                elif attr == "add_middleware":
                    mw_target: ast.AST | None = node.args[0] if node.args else None
                    unpacked_dicts: list[ast.Dict] = []
                    for kw in node.keywords:
                        if kw.arg == "middleware_class" and mw_target is None:
                            mw_target = kw.value
                        elif kw.arg is None:
                            for resolved_kw in _resolve_exprs(kw.value, stack):
                                if isinstance(resolved_kw, ast.Dict):
                                    unpacked_dicts.append(resolved_kw)
                    if mw_target is None:
                        for d_node in unpacked_dicts:
                            for k_node, v_node in zip(d_node.keys, d_node.values, strict=False):
                                if isinstance(k_node, ast.Constant) and k_node.value == "middleware_class":
                                    mw_target = v_node
                                    break
                            if mw_target is not None:
                                break
                    if mw_target is not None and _is_cors_middleware_expr(mw_target, stack):
                        cors_linenos.append(node.lineno)
                        for kw in node.keywords:
                            if kw.arg in {"allow_origins", "allow_origin_regex"}:
                                _check_cors_kw(kw.arg, kw.value, node.lineno, stack)
                        for d_node in unpacked_dicts:
                            for k_node, v_node in zip(d_node.keys, d_node.values, strict=False):
                                if isinstance(k_node, ast.Constant) and k_node.value in {
                                    "allow_origins",
                                    "allow_origin_regex",
                                }:
                                    _check_cors_kw(str(k_node.value), v_node, node.lineno, stack)

            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Call) and _is_mutating_route_call(node.func, stack):
                route_call = node.func
                handler_arg: ast.AST | None = node.args[0] if node.args else None
                if handler_arg is None:
                    for kw in node.keywords:
                        if kw.arg == "func":
                            handler_arg = kw.value
                            break
                handler_name = handler_arg.id if isinstance(handler_arg, ast.Name) else "<callable>"
                if isinstance(route_call.func, ast.Attribute) and route_call.func.attr == "route":
                    violations.append(
                        f"{filename}:{route_call.lineno}: Starlette route `{handler_name}` missing Depends(require_bento_token)"
                    )
                elif not _functional_route_has_token_dependency(node, route_call, stack):
                    violations.append(
                        f"{filename}:{node.lineno}: mutating route `{handler_name}` missing Depends(require_bento_token)"
                    )

            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        if "ALLOWED_ORIGINS" in target.id.upper() and _contains_wildcard_origin(node.value, stack):
                            violations.append(f"{filename}:{node.lineno}: {target.id} contains wildcard '*'")
                        if target.id == "require_bento_token" and not _validate_require_bento_token_rhs(node.value, stack):
                            violations.append(
                                f"{filename}:{node.lineno}: local `require_bento_token` assignment shadows real verifier"
                            )

            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                if "ALLOWED_ORIGINS" in node.target.id.upper() and _contains_wildcard_origin(node.value, stack):
                    violations.append(f"{filename}:{node.lineno}: {node.target.id} contains wildcard '*'")
                if node.target.id == "require_bento_token" and not _validate_require_bento_token_rhs(node.value, stack):
                    violations.append(
                        f"{filename}:{node.lineno}: local `require_bento_token` assignment shadows real verifier"
                    )

    _visit_block(tree.body, [])

    if require_host_pin_and_cors:
        if not cors_linenos:
            violations.append(f"{filename}: missing CORSMiddleware registration")
        if not host_pin_linenos:
            violations.append(f"{filename}: missing outermost @app.middleware('http') Host-pinning middleware")
        if cors_linenos and host_pin_linenos:
            # In FastAPI/Starlette, middleware registered later runs outermost on incoming requests.
            if max(host_pin_linenos) <= max(cors_linenos):
                violations.append(
                    f"{filename}: Host-pinning middleware (line {max(host_pin_linenos)}) must be registered "
                    f"after CORSMiddleware (line {max(cors_linenos)}) so Host pinning executes outermost"
                )

    return violations


# --- Negative & Positive Analyzer Tests ---


def test_ap_sec_002_analyzer_catches_insecure_patterns_and_accepts_valid_variants() -> None:
    unauth_post = """
from fastapi import FastAPI
app = FastAPI()
@app.post("/api/mutate")
def mutate():
    return {"ok": True}
"""
    assert any("missing Depends(require_bento_token)" in v for v in analyze_fastapi_security(unauth_post, require_host_pin_and_cors=False))

    unauth_delete = """
from fastapi import APIRouter
router = APIRouter()
@router.delete("/api/item/{item_id}")
def delete_item(item_id: str):
    return {"deleted": item_id}
"""
    assert any("missing Depends(require_bento_token)" in v for v in analyze_fastapi_security(unauth_delete, require_host_pin_and_cors=False))

    unauth_api_route = """
from fastapi import FastAPI
app = FastAPI()
@app.api_route("/api/item", methods=["GET", "PATCH"])
def patch_item():
    return {"ok": True}
"""
    assert any("missing Depends(require_bento_token)" in v for v in analyze_fastapi_security(unauth_api_route, require_host_pin_and_cors=False))

    wildcard_cors = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(wildcard_cors))

    wildcard_regex_cors = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origin_regex=".*", allow_credentials=True)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origin_regex is wildcard" in v for v in analyze_fastapi_security(wildcard_regex_cors))

    missing_host_pin = """
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
"""
    assert any("missing outermost" in v for v in analyze_fastapi_security(missing_host_pin))

    inverted_middleware_order = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
"""
    assert any("registered after CORSMiddleware" in v for v in analyze_fastapi_security(inverted_middleware_order))

    valid_param_and_get = """
from typing import Annotated
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from tanukura_bento.auth import require_bento_token

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin_host_header(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if not host_header or host_header not in pinned_hosts:
        return JSONResponse({"detail": "untrusted Host header"}, status_code=403)
    return await call_next(request)

@app.get("/api/health")
def health():
    return {"status": "ok"}

@app.post("/api/param-dep")
def create_item(_tok: str = Depends(require_bento_token)):
    return {"created": True}

@app.put("/api/annotated-dep")
def update_item(_tok: Annotated[str, Depends(require_bento_token)]):
    return {"updated": True}
"""
    assert analyze_fastapi_security(valid_param_and_get) == []
    assert count_mutating_routes(valid_param_and_get) == 2


def test_ap_sec_002_analyzer_hardened_against_evasion_and_router_depends() -> None:
    # 2c: Locally-shadowed stub require_bento_token must be flagged
    shadowed_stub_token = """
from fastapi import Depends, FastAPI
app = FastAPI()

def require_bento_token():
    return None

@app.post("/api/mutate", dependencies=[Depends(require_bento_token)])
def mutate():
    return {"ok": True}
"""
    viols_2c = analyze_fastapi_security(shadowed_stub_token, require_host_pin_and_cors=False)
    assert any("local `require_bento_token` definition lacks real token verification" in v for v in viols_2c)

    # 2c positive: Legitimate except ImportError fallback (vm-vanguard pattern) is permitted
    legit_fallback_token = """
import hmac
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

try:
    from tanukura_bento import require_bento_token
except ImportError:
    def verify_bento_token(candidate: str | None) -> bool:
        return bool(candidate and hmac.compare_digest(candidate, "secret"))

    def require_bento_token(x_bento_token: str | None = Header(default=None)):
        if not verify_bento_token(x_bento_token):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)

@app.post("/api/mutate", dependencies=[Depends(require_bento_token)])
def mutate():
    return {"ok": True}
"""
    assert analyze_fastapi_security(legit_fallback_token) == []

    # 3b: Import-aliased CORSMiddleware (standalone and duplicated alongside a valid registration)
    aliased_cors_duplicate = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.cors import CORSMiddleware as CORS
from fastapi.responses import JSONResponse

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
app.add_middleware(CORS, allow_origins=["*"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    viols_3b = analyze_fastapi_security(aliased_cors_duplicate)
    assert any("allow_origins contains '*'" in v for v in viols_3b)

    module_attr_cors = """
from fastapi import FastAPI, Request
from fastapi.middleware import cors
from fastapi.responses import JSONResponse

app = FastAPI()
app.add_middleware(cors.CORSMiddleware, allow_origins=["*"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(module_attr_cors))

    # 6b: middleware_class= keyword registration with aliased CORSMiddleware
    kw_cors_wildcard = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware as CORS
from fastapi.responses import JSONResponse

app = FastAPI()
app.add_middleware(middleware_class=CORS, allow_origins=["*"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(kw_cors_wildcard))

    kw_cors_valid = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware as CORS
from fastapi.responses import JSONResponse

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(middleware_class=CORS, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert analyze_fastapi_security(kw_cors_valid) == []

    # 3e: Permissive / unanchored / non-loopback allow_origin_regex vs LOOPBACK_ORIGIN_REGEX
    for bad_regex in (
        "https?://.*",
        "(?i).*",
        "^https?://localhost",
        "https?://127\\.0\\.0\\.1$",
        "^https?://attacker\\.org$",
    ):
        permissive_regex_snippet = f"""
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

app = FastAPI()
pinned_hosts = {{"127.0.0.1:8760"}}
app.add_middleware(CORSMiddleware, allow_origin_regex={bad_regex!r})

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({{"detail": "bad"}}, status_code=403)
    return await call_next(request)
"""
        viols_3e = analyze_fastapi_security(permissive_regex_snippet)
        assert any("allow_origin_regex is wildcard" in v for v in viols_3e), f"Failed to catch {bad_regex!r}"

    loopback_regex_valid = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from tanukura_bento.fastapi_kit import LOOPBACK_ORIGIN_REGEX

def build_app(port: int | None = None):
    app = FastAPI()
    pinned_hosts = {"127.0.0.1", "localhost"}
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=LOOPBACK_ORIGIN_REGEX if port is None else None,
    )

    @app.middleware("http")
    async def _pin(request: Request, call_next):
        host_header = (request.headers.get("host") or "").strip().lower()
        if host_header not in pinned_hosts:
            return JSONResponse({"detail": "bad"}, status_code=403)
        return await call_next(request)
    return app
"""
    assert analyze_fastapi_security(loopback_regex_valid) == []
    assert _is_safe_loopback_origin_regex(LOOPBACK_ORIGIN_REGEX)

    # 3f: Indirect variable assignments for allow_origins & allow_origin_regex
    indirect_origins_var = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

ORIGINS = ["*"]
BAD_REGEX = "https?://.*"

def build():
    local_origins = ORIGINS
    app = FastAPI()
    pinned_hosts = {"127.0.0.1:8760"}
    app.add_middleware(CORSMiddleware, allow_origins=local_origins, allow_origin_regex=BAD_REGEX)

    @app.middleware("http")
    async def _pin(request: Request, call_next):
        host_header = (request.headers.get("host") or "").strip().lower()
        if host_header not in pinned_hosts:
            return JSONResponse({"detail": "bad"}, status_code=403)
        return await call_next(request)
    return app
"""
    viols_3f = analyze_fastapi_security(indirect_origins_var)
    assert any("allow_origins contains '*'" in v for v in viols_3f)
    assert any("allow_origin_regex is wildcard" in v for v in viols_3f)

    # 4b: Host-pinning middleware with stray 403 constant that never returns/raises 403
    fake_host_pin_mw = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    _ = host_header in pinned_hosts
    _code = 403
    return await call_next(request)
"""
    viols_4b = analyze_fastapi_security(fake_host_pin_mw)
    assert any("missing outermost" in v for v in viols_4b)

    # 4b positive: Host-pinning middleware raising HTTPException(status_code=403) is accepted
    raise_host_pin_mw = """
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="bad host")
    return await call_next(request)
"""
    assert analyze_fastapi_security(raise_host_pin_mw) == []

    # 6a: Starlette add_route & @app.route mutating methods vs read-only GET
    starlette_mutating_routes = """
from fastapi import FastAPI
app = FastAPI()

async def endpoint_a(request):
    return {"ok": True}

app.add_route("/a", endpoint_a, methods=["POST"])
app.add_route("/ro1", endpoint_a)

@app.route("/b", methods=["GET", "PUT"])
async def endpoint_b(request):
    return {"ok": True}

@app.route("/ro2", methods=["GET"])
async def endpoint_ro(request):
    return {"ok": True}
"""
    assert count_mutating_routes(starlette_mutating_routes) == 2
    viols_6a = analyze_fastapi_security(starlette_mutating_routes, require_host_pin_and_cors=False)
    assert any("add_route" in v and "require_bento_token" in v for v in viols_6a)
    assert any("Starlette route `endpoint_b`" in v and "require_bento_token" in v for v in viols_6a)
    assert not any("endpoint_ro" in v for v in viols_6a)

    # 5a: APIRouter(dependencies=[Depends(require_bento_token)]) & include_router(..., dependencies=...)
    router_level_auth = """
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from tanukura_bento.auth import require_bento_token

app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])

@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)

auth_router = APIRouter(prefix="/v1", dependencies=[Depends(require_bento_token)])

@auth_router.post("/ok")
def ok_route():
    return {"ok": True}

inc_router = APIRouter(prefix="/v2")

@inc_router.delete("/item")
def inc_route():
    return {"ok": True}

app.include_router(auth_router)
app.include_router(inc_router, dependencies=[Depends(require_bento_token)])
"""
    assert analyze_fastapi_security(router_level_auth) == []
    assert count_mutating_routes(router_level_auth) == 2

    unprotected_router_snippet = """
from fastapi import APIRouter, Depends, FastAPI
from tanukura_bento.auth import require_bento_token

app = FastAPI()
auth_router = APIRouter(dependencies=[Depends(require_bento_token)])
bad_router = APIRouter()

@auth_router.post("/ok")
def ok_route():
    return {"ok": True}

@bad_router.post("/bad")
def bad_route():
    return {"bad": True}

app.include_router(auth_router)
app.include_router(bad_router)
"""
    viols_5a_bad = analyze_fastapi_security(unprotected_router_snippet, require_host_pin_and_cors=False)
    assert len(viols_5a_bad) == 1
    assert "bad_route" in viols_5a_bad[0]


def test_ap_sec_002_analyzer_closes_iteration3_evasion_vectors() -> None:
    # N4 & N5: Structural loopback-regex safety blocks arbitrary domains and dot-traps
    for bad_regex in (
        r"^https?://(127\.0\.0\.1|localhost|attacker\.io)(:\d+)?$",
        r"^https?://127\.0\.0\.1\.attacker\.io$",
        r"^https?://localhost\.attacker\.org$",
        r"^https?://(localhost|evil\.org)(:\d+)?$",
        r"^https?://127\.0\.0\.[0-9]$",
        r"^https?://localhost",
        r"https?://localhost$",
    ):
        assert not _is_safe_loopback_origin_regex(bad_regex), f"Expected unsafe regex: {bad_regex!r}"
        snippet = f"""
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {{"127.0.0.1:8760"}}
app.add_middleware(CORSMiddleware, allow_origin_regex={bad_regex!r})
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({{"detail": "bad"}}, status_code=403)
    return await call_next(request)
"""
        assert any("allow_origin_regex is wildcard" in v for v in analyze_fastapi_security(snippet)), bad_regex

    for good_regex in (
        LOOPBACK_ORIGIN_REGEX,
        r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        r"^https?://localhost(:\d+)?$",
        r"^http://127\.0\.0\.1:8760$",
    ):
        assert _is_safe_loopback_origin_regex(good_regex), f"Expected safe regex: {good_regex!r}"

    # N8: Constant truthy `if True:` / `if 1:` with unconditional return makes trailing 403 unreachable
    for truth_cond in ("True", "1"):
        n8_snippet = f"""
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {{"127.0.0.1:8760"}}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if {truth_cond}:
        return await call_next(request)
    if host_header not in pinned_hosts:
        return JSONResponse({{"detail": "bad"}}, status_code=403)
"""
        viols_n8 = analyze_fastapi_security(n8_snippet)
        assert any("missing outermost" in v for v in viols_n8), truth_cond

    # N11: Non-import reassignment aliasing of `require_bento_token`
    n11_alias_noop = """
from fastapi import Depends, FastAPI
from tanukura_bento.auth import require_bento_token
app = FastAPI()
def _noop():
    return None
require_bento_token = _noop
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert any("shadows real verifier" in v for v in analyze_fastapi_security(n11_alias_noop, require_host_pin_and_cors=False))

    n11_call_shadow = """
from fastapi import Depends, FastAPI
app = FastAPI()
def _mk():
    return lambda: None
require_bento_token = _mk()
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert any("shadows real verifier" in v for v in analyze_fastapi_security(n11_call_shadow, require_host_pin_and_cors=False))

    n11_unknown_alias = """
from fastapi import Depends, FastAPI
app = FastAPI()
require_bento_token = unknown_verifier
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert any("shadows real verifier" in v for v in analyze_fastapi_security(n11_unknown_alias, require_host_pin_and_cors=False))

    n11_valid_alias = """
import hmac
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
def _real_verifier(x_bento_token: str | None = Header(default=None)):
    if not x_bento_token or not hmac.compare_digest(x_bento_token, "secret"):
        raise HTTPException(status_code=403, detail="forbidden")
require_bento_token = _real_verifier
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert analyze_fastapi_security(n11_valid_alias) == []

    # N13b: `add_middleware(**cfg)` dict unpacking with `middleware_class`
    n13b_snippet = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
cfg = {"middleware_class": CORSMiddleware, "allow_origins": ["*"]}
app.add_middleware(**cfg)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(n13b_snippet))

    n13b_valid = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
cfg = {"middleware_class": CORSMiddleware, "allow_origins": ["http://127.0.0.1:8760"]}
app.add_middleware(**cfg)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert analyze_fastapi_security(n13b_valid) == []

    # N14: Second CORSMiddleware registered after Host pinning must be caught
    n14_snippet = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:8760"])
"""
    assert any("registered after CORSMiddleware" in v for v in analyze_fastapi_security(n14_snippet))

    # N15: Non-decorator functional route calls `app.post("/x")(handler)`
    n15_unauth = """
from fastapi import FastAPI
app = FastAPI()
def handler():
    return {"ok": True}
app.post("/x")(handler)
app.api_route("/y", methods=["POST"])(handler)
app.route("/z", methods=["POST"])(handler)
"""
    assert count_mutating_routes(n15_unauth) == 3
    viols_n15 = analyze_fastapi_security(n15_unauth, require_host_pin_and_cors=False)
    assert len(viols_n15) == 3

    n15_valid = """
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from tanukura_bento.auth import require_bento_token
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:8760"])
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
def authed_handler(_tok: str = Depends(require_bento_token)):
    return {"ok": True}
def plain_handler():
    return {"ok": True}
app.post("/x")(authed_handler)
app.api_route("/y", methods=["POST"], dependencies=[Depends(require_bento_token)])(plain_handler)
"""
    assert count_mutating_routes(n15_valid) == 2
    assert analyze_fastapi_security(n15_valid) == []

    # N16: Dead ternary `Depends(require_bento_token) if False else None`
    n16_dead_ternary = """
from fastapi import Depends, FastAPI
from tanukura_bento.auth import require_bento_token
app = FastAPI()
@app.post("/x")
def x(_tok=Depends(require_bento_token) if False else None):
    return {"ok": True}
@app.post("/y")
def y(_tok=Depends(require_bento_token) if some_flag else None):
    return {"ok": True}
"""
    viols_n16 = analyze_fastapi_security(n16_dead_ternary, require_host_pin_and_cors=False)
    assert len(viols_n16) == 2

    # N17: List `.append` / `.extend` wildcard origin mutation
    n17_append = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
ORIGINS = ["http://127.0.0.1:8760"]
ORIGINS.append("*")
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(n17_append))

    n17_extend = """
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {"127.0.0.1:8760"}
ORIGINS = ["http://127.0.0.1:8760"]
ORIGINS.extend(["*"])
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS)
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({"detail": "bad"}, status_code=403)
    return await call_next(request)
"""
    assert any("allow_origins contains '*'" in v for v in analyze_fastapi_security(n17_extend))

    # N18: f-string / dynamic `allow_origin_regex`
    for n18_expr in (
        'f"^https?://{evil}$"',
        'f"^https?://{get_evil()}$"',
        "dynamic_regex",
    ):
        n18_snippet = f"""
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
app = FastAPI()
pinned_hosts = {{"127.0.0.1:8760"}}
evil = "evil.org"
app.add_middleware(CORSMiddleware, allow_origin_regex={n18_expr})
@app.middleware("http")
async def _pin(request: Request, call_next):
    host_header = (request.headers.get("host") or "").strip().lower()
    if host_header not in pinned_hosts:
        return JSONResponse({{"detail": "bad"}}, status_code=403)
    return await call_next(request)
"""
        assert any("allow_origin_regex is wildcard" in v for v in analyze_fastapi_security(n18_snippet)), n18_expr

    # N19: Constant `compare_digest("a", "a")` and unreachable `raise HTTPException(403)`
    n19_const_compare = """
import hmac
from fastapi import Depends, FastAPI, HTTPException
app = FastAPI()
def require_bento_token():
    if hmac.compare_digest("a", "a"):
        return None
    raise HTTPException(status_code=403, detail="forbidden")
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert any("lacks real token verification" in v for v in analyze_fastapi_security(n19_const_compare, require_host_pin_and_cors=False))

    n19_unreachable_403 = """
import hmac
from fastapi import Depends, FastAPI, Header, HTTPException
app = FastAPI()
def require_bento_token(x_bento_token: str | None = Header(default=None)):
    if not hmac.compare_digest(x_bento_token or "", "secret"):
        pass
    if True:
        return None
    raise HTTPException(status_code=403, detail="forbidden")
@app.post("/x", dependencies=[Depends(require_bento_token)])
def x():
    return {"ok": True}
"""
    assert any("lacks real token verification" in v for v in analyze_fastapi_security(n19_unreachable_403, require_host_pin_and_cors=False))


# --- Cross-App Unconditional AST Verification ---


def test_ap_sec_002_all_apps_enforce_token_loopback_cors_and_host_pin() -> None:
    """WB-01: All 7 FastAPI service/router modules enforce auth, loopback CORS, and Host pinning."""
    all_violations: list[str] = []
    for name, path, min_routes, require_mw in APP_SECURITY_TARGETS:
        assert path.exists(), f"Expected target file missing for {name}: {path}"
        source = path.read_text(encoding="utf-8")
        route_count = count_mutating_routes(source)
        assert route_count >= min_routes, (
            f"{name} ({path}) expected at least {min_routes} mutating routes, found {route_count}"
        )
        violations = analyze_fastapi_security(
            source,
            filename=f"{name}:{path.name}",
            require_host_pin_and_cors=require_mw,
        )
        all_violations.extend(violations)

    assert all_violations == [], "AP-SEC-002 violations:\n" + "\n".join(all_violations)


# --- Runtime `app.routes` & `TestClient` Verification ---


def _iter_api_routes(routes: list[Any]) -> list[APIRoute]:
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
        elif hasattr(route, "original_router") and getattr(route.original_router, "routes", None):
            found.extend(_iter_api_routes(route.original_router.routes))
        elif hasattr(route, "routes") and route.routes:
            found.extend(_iter_api_routes(route.routes))
    return found


def _assert_runtime_mutating_routes_require_token(app: FastAPI, app_name: str) -> int:
    checked = 0
    for route in _iter_api_routes(app.routes):
        methods = set(route.methods or set())
        if not (methods & MUTATING_HTTP_METHODS):
            continue
        checked += 1
        dep_calls = [dep.call for dep in route.dependant.dependencies]
        has_token_dep = any(
            call is require_bento_token or getattr(call, "__name__", "") == "require_bento_token"
            for call in dep_calls
        )
        assert has_token_dep, (
            f"{app_name} mutating route {sorted(methods)} {route.path} missing runtime require_bento_token dependency"
        )
    assert checked >= 1, f"{app_name} had no mutating APIRoutes inspected"
    return checked


def _assert_http_security_surface(
    client: TestClient,
    *,
    health_path: str,
    mutating_method: str,
    mutating_path: str,
    mutating_body: dict[str, Any],
    good_origin: str,
) -> None:
    assert client.get(health_path).status_code == 200
    assert client.get(health_path, headers={"Host": "evil.example"}).status_code == 403
    assert client.request(mutating_method, mutating_path, json=mutating_body).status_code == 403
    assert (
        client.request(
            mutating_method,
            mutating_path,
            json=mutating_body,
            headers={TOKEN_HEADER: "invalid-token"},
        ).status_code
        == 403
    )

    evil_cors = client.get(health_path, headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in evil_cors.headers}

    good_cors = client.get(health_path, headers={"Origin": good_origin})
    assert good_cors.headers.get("access-control-allow-origin") == good_origin


def test_ap_sec_002_runtime_routes_and_http_guards_for_suite_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bento_home = tmp_path / "bento_home"
    bento_home.mkdir(parents=True, exist_ok=True)
    puppy_home = tmp_path / ".code_puppy"
    puppy_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(puppy_home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    hub_app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    assert _assert_runtime_mutating_routes_require_token(hub_app, "hub_api") >= 15

    hub_client = TestClient(hub_app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")
    _assert_http_security_surface(
        hub_client,
        health_path="/api/health",
        mutating_method="POST",
        mutating_path="/api/hub/signals",
        mutating_body={"title": "Test", "category": "protocol_standard", "summary": "S"},
        good_origin=f"http://127.0.0.1:{DEFAULT_HUB_PORT}",
    )

    mcp_app = create_standalone_mcp_http_app(puppy_home=puppy_home, host="127.0.0.1", port=8762)
    assert _assert_runtime_mutating_routes_require_token(mcp_app, "mcp_server") >= 1
    mcp_client = TestClient(mcp_app, base_url="http://127.0.0.1:8762")
    _assert_http_security_surface(
        mcp_client,
        health_path="/mcp",
        mutating_method="POST",
        mutating_path="/mcp",
        mutating_body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        good_origin="http://127.0.0.1:8762",
    )

    kit_app = FastAPI()
    kit_manifest = BentoAppManifest(
        app_id="kit-check",
        name="Kit Check",
        base_url="http://127.0.0.1:8798",
        port=8798,
    )
    kit_app.include_router(create_bento_router(kit_manifest, registry=reg))
    assert _assert_runtime_mutating_routes_require_token(kit_app, "fastapi_kit") == 1
    kit_client = TestClient(kit_app)
    assert kit_client.post("/api/bento/events", json={"topic": "t", "source_app": "a", "payload": {}}).status_code == 403
    assert (
        kit_client.post(
            "/api/bento/events",
            json={"topic": "t", "source_app": "a", "payload": {}},
            headers=auth_headers(),
        ).status_code
        == 200
    )


def test_ap_sec_002_runtime_peer_apps_when_importable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify runtime APIRoute dependencies and TestClient guards for peer repos importable in suite .venv."""
    bento_home = tmp_path / "bento_home"
    bento_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TANUKURA_BENTO_HOME", str(bento_home))
    monkeypatch.delenv("BENTO_TOKEN", raising=False)

    peer_src_dirs = [
        _tool_repo("pr-proctor") / "src",
        _tool_repo("stream-steward") / "src",
        _tool_repo("model-mapper") / "src",
        _tool_repo("vm-vanguard") / "src",
    ]
    added_paths: list[str] = []
    for src_dir in peer_src_dirs:
        if src_dir.exists() and str(src_dir) not in sys.path:
            sys.path.insert(0, str(src_dir))
            added_paths.append(str(src_dir))

    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    verified_peers: list[str] = []

    try:
        try:
            from pr_proctor.api import create_app as create_pr_proctor_app
            from pr_proctor.db import ProctorStore

            pr_store = ProctorStore(db_path=tmp_path / "proctor.db")
            pr_app = create_pr_proctor_app(
                store=pr_store,
                start_worker=False,
                register_bento=False,
                bento_registry=reg,
                bento_event_bus=bus,
            )
            assert _assert_runtime_mutating_routes_require_token(pr_app, "pr-proctor") >= 23
            pr_client = TestClient(pr_app, base_url="http://127.0.0.1:8765")
            _assert_http_security_surface(
                pr_client,
                health_path="/api/health",
                mutating_method="PUT",
                mutating_path="/api/settings",
                mutating_body={"auto_yield": True},
                good_origin="http://127.0.0.1:8765",
            )
            verified_peers.append("pr-proctor")
        except ImportError:
            pass

        try:
            from stream_steward.api import create_app as create_steward_app
            from stream_steward.db import StewardStore

            st_store = StewardStore(db_path=tmp_path / "steward.db")
            st_app = create_steward_app(
                store=st_store,
                registry=reg,
                event_bus=bus,
                register_bento=False,
            )
            assert _assert_runtime_mutating_routes_require_token(st_app, "stream-steward") >= 8
            st_client = TestClient(st_app, base_url="http://127.0.0.1:8770")
            _assert_http_security_surface(
                st_client,
                health_path="/api/health",
                mutating_method="PUT",
                mutating_path="/api/settings",
                mutating_body={"publish_bento_events": False},
                good_origin="http://127.0.0.1:8770",
            )
            verified_peers.append("stream-steward")
        except ImportError:
            pass

        try:
            from model_mapper.api.app import create_app as create_mm_app

            mm_app = create_mm_app(register_bento=False)
            assert _assert_runtime_mutating_routes_require_token(mm_app, "model-mapper") >= 44
            verified_peers.append("model-mapper")
        except ImportError:
            pass

        try:
            from vm_vanguard.bento_bridge import create_app as create_vm_app

            vm_app = create_vm_app(register_bento=False)
            assert _assert_runtime_mutating_routes_require_token(vm_app, "vm-vanguard") >= 9
            verified_peers.append("vm-vanguard")
        except ImportError:
            pass
    finally:
        for p in added_paths:
            if p in sys.path:
                sys.path.remove(p)

    assert "pr-proctor" in verified_peers
    assert "stream-steward" in verified_peers


# --- Defense-in-Depth Regression Tests: `hub_api.serve_spa` & `fastapi_kit` ---


def test_hub_serve_spa_blocks_traversal_and_api_fallthrough(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento import hub_api

    dist = tmp_path / "web_dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>Bento Hub SPA</body></html>", encoding="utf-8")
    (dist / "assets").mkdir()
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    secret_outside = tmp_path / "auth.py"
    secret_outside.write_text("SECRET_TOKEN = 'do-not-leak'\n", encoding="utf-8")
    monkeypatch.setattr(hub_api, "WEB_DIST_DIR", dist)

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    client = TestClient(app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")

    # Root & valid SPA route return index.html
    root_resp = client.get("/")
    assert root_resp.status_code == 200
    assert "Bento Hub SPA" in root_resp.text

    spa_resp = client.get("/dashboard/signals")
    assert spa_resp.status_code == 200
    assert "Bento Hub SPA" in spa_resp.text

    # Exact /api and /api/* unknown routes return 404 JSON, never index.html
    for api_path in ("/api", "/api/nonexistent", "/api/hub/does-not-exist"):
        r = client.get(api_path)
        assert r.status_code == 404, f"Expected 404 for {api_path}, got {r.status_code}"
        assert r.json() == {"detail": "Not found"}

    # Traversal and malformed paths are rejected with 404 and never leak outside files
    for vector in (
        "/%2e%2e/auth.py",
        "/%2e%2e/%2e%2e/pyproject.toml",
        "/..%5cauth.py",
        "/C:/Windows/win.ini",
        "/%00index.html",
        "/sub\\..\\..\\auth.py",
    ):
        r = client.get(vector)
        assert r.status_code == 404, f"Traversal vector {vector!r} returned {r.status_code}"
        assert "do-not-leak" not in r.text

    # Symlink / resolved target escaping web_root must also be blocked (simulate via resolve monkeypatch)
    outside_resolved = tmp_path / "outside.txt"
    outside_resolved.write_text("OUTSIDE_SECRET", encoding="utf-8")
    escape_link = dist / "escape.txt"
    try:
        escape_link.symlink_to(outside_resolved)
    except OSError:
        # Symlink creation may require Developer Mode on Windows; test via Path.resolve monkeypatch fallback
        orig_resolve = Path.resolve

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if self.name == "escape.txt":
                return outside_resolved
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", fake_resolve)

    esc_resp = client.get("/escape.txt")
    assert esc_resp.status_code == 404
    assert "OUTSIDE_SECRET" not in esc_resp.text


def test_hub_serve_spa_returns_404_when_index_removed_after_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tanukura_bento import hub_api

    dist = tmp_path / "web_dist"
    dist.mkdir()
    index_file = dist / "index.html"
    index_file.write_text("<html>SPA</html>", encoding="utf-8")
    monkeypatch.setattr(hub_api, "WEB_DIST_DIR", dist)

    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    client = TestClient(app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")

    index_file.unlink()
    resp = client.get("/unknown-route")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Frontend build not found"}


def test_fastapi_kit_sanitizes_poisoned_allowed_origins_hosts_and_bind_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert _sanitize_allowed_host("bento.internal") == "bento.internal"
    assert _sanitize_allowed_host("custom.local:9000") == "custom.local:9000"
    assert _sanitize_allowed_host("[::1]:8760") == "[::1]:8760"
    for bad_host in (
        "",
        "*",
        "null",
        "0.0.0.0",
        "0.0.0.0:8760",
        "::",
        "[::]",
        "[::]:8760",
        "127.0.0.1:80@evil.com",
        "127.0.0.1:0",
        "127.0.0.1:99999",
        "127.0.0.1:abc",
        "bento.internal/path",
        "bento.internal\\path",
        "bento.internal?x=1",
        "bento.internal#frag",
        "bento.internal space",
        "bücher.example",
    ):
        assert _sanitize_allowed_host(bad_host) is None, f"Expected None for host {bad_host!r}"

    assert _sanitize_allowed_origin("http://bento.internal:9000/") == "http://bento.internal:9000"
    assert _sanitize_allowed_origin("https://custom.local:8443") == "https://custom.local:8443"
    for bad_origin in (
        "",
        "*",
        "null",
        "http://*",
        "http://0.0.0.0:8760",
        "http://[::]:8760",
        "ftp://127.0.0.1:8760",
        "javascript:alert(1)",
        "http://user@127.0.0.1:8760",
        "http://127.0.0.1:8760/path",
        "http://127.0.0.1:8760?q=1",
        "http://127.0.0.1:8760#frag",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:0",
        "http://127.0.0.1\\bad",
    ):
        assert _sanitize_allowed_origin(bad_origin) is None, f"Expected None for origin {bad_origin!r}"

    # Unspecified bind hosts must never enter loopback_allowed_origins or loopback_allowed_hosts
    for wildcard_bind in ("0.0.0.0", "::", "[::]", "*"):
        origins_w = loopback_allowed_origins(host=wildcard_bind, port=8760)
        hosts_w = loopback_allowed_hosts(host=wildcard_bind, port=8760)
        assert not any("0.0.0.0" in o or "[::]" in o or "*" in o for o in origins_w)
        assert not any("0.0.0.0" in h or "[::]" in h or "*" in h for h in hosts_w)
        assert "http://127.0.0.1:8760" in origins_w
        assert "127.0.0.1:8760" in hosts_w

    monkeypatch.setenv(
        "BENTO_ALLOWED_ORIGINS",
        "*, null, http://0.0.0.0:8760, http://[::]:8760, ftp://127.0.0.1:8760, http://bento.internal:9000/",
    )
    monkeypatch.setenv(
        "BENTO_ALLOWED_HOSTS",
        "*, null, 0.0.0.0, [::], 127.0.0.1:80@evil.com, bento.internal, custom.local:9000",
    )

    with caplog.at_level(logging.WARNING):
        origins = loopback_allowed_origins("127.0.0.1", port=DEFAULT_HUB_PORT)
        hosts = loopback_allowed_hosts("127.0.0.1", port=DEFAULT_HUB_PORT)

    assert "*" not in origins
    assert "null" not in origins
    assert "http://0.0.0.0:8760" not in origins
    assert "http://[::]:8760" not in origins
    assert "ftp://127.0.0.1:8760" not in origins
    assert "http://bento.internal:9000" in origins

    assert "*" not in hosts
    assert "0.0.0.0" not in hosts
    assert "[::]" not in hosts
    assert "127.0.0.1:80@evil.com" not in hosts
    assert "bento.internal" in hosts
    assert "custom.local:9000" in hosts
    assert is_allowed_loopback_host("0.0.0.0", pinned_hosts=hosts, allow_any_port=True) is False
    assert is_allowed_loopback_host("bento.internal", pinned_hosts=hosts, allow_any_port=True) is True
    assert "Ignoring invalid BENTO_ALLOWED_ORIGINS entry" in caplog.text
    assert "Ignoring invalid BENTO_ALLOWED_HOSTS entry" in caplog.text

    # End-to-end Hub verification with poisoned env vars
    store = BentoHubStore(db_path=tmp_path / "hub.db")
    reg = BentoRegistry(registry_path=tmp_path / "registry.json")
    bus = BentoEventBus(db_path=tmp_path / "events.db", registry=reg)
    app = create_hub_app(store=store, registry=reg, event_bus=bus, register_bento=False)
    client = TestClient(app, base_url=f"http://127.0.0.1:{DEFAULT_HUB_PORT}")

    assert client.get("/api/health", headers={"Host": "0.0.0.0"}).status_code == 403
    assert client.get("/api/health", headers={"Host": "bento.internal"}).status_code == 200
    evil_origin = client.get("/api/health", headers={"Origin": "http://0.0.0.0:8760"})
    assert "access-control-allow-origin" not in {k.lower() for k in evil_origin.headers}
    good_custom = client.get("/api/health", headers={"Origin": "http://bento.internal:9000"})
    assert good_custom.headers.get("access-control-allow-origin") == "http://bento.internal:9000"
