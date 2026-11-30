"""RFC 8785 JCS, Ed25519 JWS signing/verification, & pure-Python Google CEL engine (`WC-03`)."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from tanukura_bento.policy.taint import TaintLevel, coerce_taint_level, taint_rank

# ---------------------------------------------------------------------------
# Pure-Python RFC 8785 JCS Canonicalization + Optional `cipher_crest` Bridge
# ---------------------------------------------------------------------------


def _jcs_format_float(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError(f"RFC 8785 JCS forbids non-finite floats: {value!r}")
    if value == 0.0:
        return "0"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    abs_val = abs(value)
    if 1e-6 <= abs_val < 1e21:
        raw = repr(value)
        if "e" not in raw and "E" not in raw:
            return raw.rstrip("0").rstrip(".") if "." in raw else raw
        sign = "-" if value < 0 else ""
        mant_str, exp_str = raw.lstrip("-").lower().split("e")
        exp = int(exp_str)
        digits = mant_str.replace(".", "")
        dot_pos = mant_str.index(".") if "." in mant_str else len(mant_str)
        new_dot = dot_pos + exp
        if new_dot <= 0:
            return f"{sign}0.{'0' * (-new_dot)}{digits}".rstrip("0").rstrip(".")
        if new_dot >= len(digits):
            return f"{sign}{digits}{'0' * (new_dot - len(digits))}"
        return f"{sign}{digits[:new_dot]}.{digits[new_dot:]}".rstrip("0").rstrip(".")
    raw = repr(value)
    mant, exp_str = raw.lower().split("e")
    if "." in mant:
        mant = mant.rstrip("0").rstrip(".")
    exp_i = int(exp_str)
    return f"{mant}e{'+' if exp_i >= 0 else ''}{exp_i}"


def canonicalize_jcs(value: Any) -> str:
    """Serialize *value* deterministically per RFC 8785 JSON Canonicalization Scheme (JCS)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _jcs_format_float(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonicalize_jcs(item) for item in value) + "]"
    if isinstance(value, Mapping):
        items = sorted(
            ((str(k), v) for k, v in value.items()),
            key=lambda kv: kv[0].encode("utf-16-be"),
        )
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{canonicalize_jcs(v)}" for k, v in items) + "}"
    if hasattr(value, "model_dump"):
        return canonicalize_jcs(value.model_dump(mode="json", by_alias=True))
    return canonicalize_jcs(str(value))


def canonical_sha256(value: Any) -> str:
    """Return lowercase 64-hex SHA-256 over RFC 8785 canonical JSON."""
    return hashlib.sha256(canonicalize_jcs(value).encode("utf-8")).hexdigest()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(segment: str) -> bytes:
    cleaned = segment.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]*", cleaned):
        raise ValueError("Invalid base64url characters")
    rem = len(cleaned) % 4
    if rem == 1:
        raise ValueError("Invalid base64url padding")
    return base64.urlsafe_b64decode((cleaned + ("=" * ((4 - rem) % 4))).encode("ascii"))


def _load_cipher_crest_engine() -> Any | None:
    try:
        import cipher_crest.engine as cc_eng

        return cc_eng
    except ImportError:
        cc_src = Path(__file__).resolve().parents[4] / "tanukura-tools" / "cipher-crest" / "src"
        if cc_src.is_dir() and str(cc_src) not in sys.path:
            sys.path.insert(0, str(cc_src))
            try:
                import cipher_crest.engine as cc_eng

                return cc_eng
            except ImportError:
                return None
        return None


def generate_ed25519_keypair() -> dict[str, Any]:
    """Generate an Ed25519 OKP keypair (via `cipher-crest` or `cryptography`)."""
    cc = _load_cipher_crest_engine()
    if cc is not None and hasattr(cc, "generate_ed25519_keypair"):
        return dict(cc.generate_ed25519_keypair())

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    d_b64 = _b64url_encode(
        priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    x_b64 = _b64url_encode(
        pub.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    )
    kid = _b64url_encode(
        hashlib.sha256(canonicalize_jcs({"crv": "Ed25519", "kty": "OKP", "x": x_b64}).encode("utf-8")).digest()
    )
    return {
        "kid": kid,
        "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": x_b64, "kid": kid, "alg": "EdDSA", "use": "sig"},
        "private_jwk": {"kty": "OKP", "crv": "Ed25519", "x": x_b64, "d": d_b64, "kid": kid, "alg": "EdDSA", "use": "sig"},
    }


def sign_jws_eddsa(payload: Mapping[str, Any] | str | bytes, private_jwk: Mapping[str, Any]) -> str:
    """Create a compact RFC 7515 EdDSA JWS over *payload*."""
    cc = _load_cipher_crest_engine()
    if cc is not None and hasattr(cc, "sign_jws_eddsa"):
        return str(cc.sign_jws_eddsa(payload, private_jwk))

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.from_private_bytes(_b64url_decode(str(private_jwk["d"])))
    hdr = {"alg": "EdDSA", "typ": "JOSE"}
    if private_jwk.get("kid"):
        hdr["kid"] = str(private_jwk["kid"])
    if isinstance(payload, bytes):
        p_bytes = payload
    elif isinstance(payload, str):
        p_bytes = payload.encode("utf-8")
    else:
        p_bytes = canonicalize_jcs(payload).encode("utf-8")
    h_b64 = _b64url_encode(canonicalize_jcs(hdr).encode("utf-8"))
    p_b64 = _b64url_encode(p_bytes)
    sig = priv.sign(f"{h_b64}.{p_b64}".encode("ascii"))
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}"


def verify_jws_eddsa(jws_token: str, public_jwk: Mapping[str, Any]) -> dict[str, Any]:
    """Verify a compact RFC 7515 EdDSA JWS against *public_jwk*."""
    cc = _load_cipher_crest_engine()
    if cc is not None and hasattr(cc, "verify_jws_eddsa"):
        return dict(cc.verify_jws_eddsa(jws_token, public_jwk))

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not isinstance(jws_token, str):
        return {"valid": False, "error": "JWS token must be a string", "header": {}, "payload": None}
    parts = jws_token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        return {"valid": False, "error": "Malformed JWS", "header": {}, "payload": None}
    h_b64, p_b64, s_b64 = parts
    try:
        hdr = json.loads(_b64url_decode(h_b64).decode("utf-8"))
        if not isinstance(hdr, dict) or hdr.get("alg") != "EdDSA":
            return {"valid": False, "error": "Disallowed JWS algorithm", "header": hdr if isinstance(hdr, dict) else {}, "payload": None}
        sig = _b64url_decode(s_b64)
        pub = Ed25519PublicKey.from_public_bytes(_b64url_decode(str(public_jwk["x"])))
        pub.verify(sig, f"{h_b64}.{p_b64}".encode("ascii"))
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
    except (InvalidSignature, Exception) as exc:
        return {"valid": False, "error": str(exc), "header": {}, "payload": None}
    return {"valid": True, "error": None, "header": hdr, "payload": payload, "kid": hdr.get("kid")}


# ---------------------------------------------------------------------------
# Pure-Python Non-Turing-Complete Google CEL Lexer, Parser & AST Evaluator
# ---------------------------------------------------------------------------

_MAX_CEL_ITERATIONS = 1024
_MAX_CEL_AST_DEPTH = 64


class CelCompileError(ValueError):
    """Raised when a Google CEL expression is syntactically invalid."""


class CelEvalError(RuntimeError):
    """Raised when a Google CEL expression fails evaluation."""


@dataclass(frozen=True)
class _Token:
    kind: str
    value: Any
    pos: int


_CEL_KEYWORDS = frozenset({"true", "false", "null", "in"})
_TWO_CHAR_OPS = frozenset({"==", "!=", "<=", ">=", "&&", "||"})
_SINGLE_CHAR_OPS = frozenset({"<", ">", "!", "+", "-", "*", "/", "%", "?", ":", ".", ",", "(", ")", "[", "]", "{", "}"})


def _tokenize_cel(expr: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if i + 1 < n and expr[i : i + 2] in _TWO_CHAR_OPS:
            tokens.append(_Token("OP", expr[i : i + 2], i))
            i += 2
            continue
        if ch in _SINGLE_CHAR_OPS:
            tokens.append(_Token(ch if ch in "()[]{}.,?:" else "OP", ch, i))
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            chars: list[str] = []
            while i < n and expr[i] != quote:
                if expr[i] == "\\":
                    i += 1
                    if i >= n:
                        raise CelCompileError(f"Unterminated escape in string at {i}")
                    esc = expr[i]
                    chars.append({"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'"}.get(esc, esc))
                else:
                    chars.append(expr[i])
                i += 1
            if i >= n:
                raise CelCompileError("Unterminated string literal in CEL expression")
            i += 1
            tokens.append(_Token("STR", "".join(chars), i))
            continue
        if ch.isdigit():
            start = i
            is_float = False
            while i < n and expr[i].isdigit():
                i += 1
            if i < n and expr[i] == "." and i + 1 < n and expr[i + 1].isdigit():
                is_float = True
                i += 1
                while i < n and expr[i].isdigit():
                    i += 1
            raw_num = expr[start:i]
            tokens.append(_Token("NUM", float(raw_num) if is_float else int(raw_num), start))
            continue
        if ch.isalpha() or ch == "_":
            start = i
            while i < n and (expr[i].isalnum() or expr[i] == "_"):
                i += 1
            ident = expr[start:i]
            if ident in _CEL_KEYWORDS:
                if ident == "true":
                    tokens.append(_Token("BOOL", True, start))
                elif ident == "false":
                    tokens.append(_Token("BOOL", False, start))
                elif ident == "null":
                    tokens.append(_Token("NULL", None, start))
                else:
                    tokens.append(_Token("OP", "in", start))
            else:
                tokens.append(_Token("IDENT", ident, start))
            continue
        raise CelCompileError(f"Unexpected character {ch!r} at position {i} in CEL expression")
    tokens.append(_Token("EOF", None, n))
    return tokens


# AST node types (pure immutable tuples/dataclasses)
@dataclass(frozen=True)
class _LitNode:
    value: Any


@dataclass(frozen=True)
class _IdentNode:
    name: str


@dataclass(frozen=True)
class _ListNode:
    elements: tuple[Any, ...]


@dataclass(frozen=True)
class _MapNode:
    entries: tuple[tuple[Any, Any], ...]


@dataclass(frozen=True)
class _UnaryNode:
    op: str
    operand: Any


@dataclass(frozen=True)
class _BinaryNode:
    op: str
    left: Any
    right: Any


@dataclass(frozen=True)
class _TernaryNode:
    cond: Any
    if_true: Any
    if_false: Any


@dataclass(frozen=True)
class _AttrNode:
    target: Any
    field: str


@dataclass(frozen=True)
class _IndexNode:
    target: Any
    index: Any


@dataclass(frozen=True)
class _CallNode:
    target: Any | None
    name: str
    args: tuple[Any, ...]


class _CelParser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.depth = 0

    def _peek(self) -> _Token:
        return self.tokens[self.pos]

    def _consume(self, kind: str | None = None, value: Any = None) -> _Token:
        tok = self.tokens[self.pos]
        if kind is not None and tok.kind != kind:
            raise CelCompileError(f"Expected {kind}, got {tok.kind} ({tok.value!r}) at pos {tok.pos}")
        if value is not None and tok.value != value:
            raise CelCompileError(f"Expected {value!r}, got {tok.value!r} at pos {tok.pos}")
        self.pos += 1
        return tok

    def parse(self) -> Any:
        node = self._parse_ternary()
        if self._peek().kind != "EOF":
            tok = self._peek()
            raise CelCompileError(f"Unexpected trailing token {tok.value!r} at pos {tok.pos}")
        return node

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > _MAX_CEL_AST_DEPTH:
            raise CelCompileError("CEL expression nesting exceeds maximum AST depth")

    def _leave(self) -> None:
        self.depth -= 1

    def _parse_ternary(self) -> Any:
        self._enter()
        try:
            cond = self._parse_or()
            if self._peek().kind == "?":
                self._consume("?")
                true_branch = self._parse_ternary()
                self._consume(":")
                false_branch = self._parse_ternary()
                return _TernaryNode(cond, true_branch, false_branch)
            return cond
        finally:
            self._leave()

    def _parse_or(self) -> Any:
        node = self._parse_and()
        while self._peek().kind == "OP" and self._peek().value == "||":
            self._consume()
            node = _BinaryNode("||", node, self._parse_and())
        return node

    def _parse_and(self) -> Any:
        node = self._parse_rel()
        while self._peek().kind == "OP" and self._peek().value == "&&":
            self._consume()
            node = _BinaryNode("&&", node, self._parse_rel())
        return node

    def _parse_rel(self) -> Any:
        node = self._parse_add()
        while self._peek().kind == "OP" and self._peek().value in ("==", "!=", "<", "<=", ">", ">=", "in"):
            op = self._consume().value
            node = _BinaryNode(op, node, self._parse_add())
        return node

    def _parse_add(self) -> Any:
        node = self._parse_mul()
        while self._peek().kind == "OP" and self._peek().value in ("+", "-"):
            op = self._consume().value
            node = _BinaryNode(op, node, self._parse_mul())
        return node

    def _parse_mul(self) -> Any:
        node = self._parse_unary()
        while self._peek().kind == "OP" and self._peek().value in ("*", "/", "%"):
            op = self._consume().value
            node = _BinaryNode(op, node, self._parse_unary())
        return node

    def _parse_unary(self) -> Any:
        if self._peek().kind == "OP" and self._peek().value in ("!", "-"):
            op = self._consume().value
            return _UnaryNode(op, self._parse_unary())
        return self._parse_postfix()

    def _parse_postfix(self) -> Any:
        node = self._parse_primary()
        while True:
            tok = self._peek()
            if tok.kind == ".":
                self._consume(".")
                field_tok = self._consume("IDENT")
                if self._peek().kind == "(":
                    args = self._parse_arg_list()
                    node = _CallNode(node, str(field_tok.value), args)
                else:
                    node = _AttrNode(node, str(field_tok.value))
            elif tok.kind == "[":
                self._consume("[")
                idx = self._parse_ternary()
                self._consume("]")
                node = _IndexNode(node, idx)
            else:
                break
        return node

    def _parse_arg_list(self) -> tuple[Any, ...]:
        self._consume("(")
        args: list[Any] = []
        if self._peek().kind != ")":
            args.append(self._parse_ternary())
            while self._peek().kind == ",":
                self._consume(",")
                args.append(self._parse_ternary())
        self._consume(")")
        return tuple(args)

    def _parse_primary(self) -> Any:
        tok = self._peek()
        if tok.kind in ("NUM", "STR", "BOOL", "NULL"):
            self._consume()
            return _LitNode(tok.value)
        if tok.kind == "IDENT":
            ident = self._consume().value
            if self._peek().kind == "(":
                args = self._parse_arg_list()
                return _CallNode(None, str(ident), args)
            return _IdentNode(str(ident))
        if tok.kind == "(":
            self._consume("(")
            inner = self._parse_ternary()
            self._consume(")")
            return inner
        if tok.kind == "[":
            self._consume("[")
            elems: list[Any] = []
            if self._peek().kind != "]":
                elems.append(self._parse_ternary())
                while self._peek().kind == ",":
                    self._consume(",")
                    if self._peek().kind == "]":
                        break
                    elems.append(self._parse_ternary())
            self._consume("]")
            return _ListNode(tuple(elems))
        if tok.kind == "{":
            self._consume("{")
            entries: list[tuple[Any, Any]] = []
            if self._peek().kind != "}":
                k = self._parse_ternary()
                self._consume(":")
                v = self._parse_ternary()
                entries.append((k, v))
                while self._peek().kind == ",":
                    self._consume(",")
                    if self._peek().kind == "}":
                        break
                    k = self._parse_ternary()
                    self._consume(":")
                    v = self._parse_ternary()
                    entries.append((k, v))
            self._consume("}")
            return _MapNode(tuple(entries))
        raise CelCompileError(f"Unexpected token {tok.kind} ({tok.value!r}) at pos {tok.pos}")


def compile_cel(expr: str) -> Any:
    """Compile a Google CEL expression into an immutable AST."""
    if not isinstance(expr, str) or not expr.strip():
        raise CelCompileError("CEL expression must be a non-empty string")
    tokens = _tokenize_cel(expr)
    return _CelParser(tokens).parse()


def _resolve_field(obj: Any, field: str) -> Any:
    if obj is None:
        raise CelEvalError(f"Cannot access attribute {field!r} on null")
    if isinstance(obj, Mapping):
        if field not in obj:
            raise CelEvalError(f"Unknown CEL attribute {field!r}")
        return obj[field]
    if hasattr(obj, field):
        return getattr(obj, field)
    raise CelEvalError(f"Unknown CEL attribute {field!r}")


def _has_field(node: Any, env: Mapping[str, Any]) -> bool:
    if isinstance(node, _AttrNode):
        parent = _eval_ast(node.target, env)
        if isinstance(parent, Mapping):
            return node.field in parent and parent[node.field] is not None
        return hasattr(parent, node.field) and getattr(parent, node.field) is not None
    if isinstance(node, _IdentNode):
        return node.name in env and env[node.name] is not None
    return False


_MAX_REGEX_PATTERN_LEN = 256
_MAX_REGEX_INPUT_LEN = 4096
_MAX_REGEX_REPEAT = 1024
_MAX_AMBIGUOUS_ALTS = 4
_MAX_NFA_STATES = 8192


def _parse_brace_quantifier_bounds(pattern: str, idx: int) -> tuple[bool, int, int | None, bool, bool, int]:
    """Return `(is_quantifier, lo, hi, is_unbounded, is_optional, end_idx)` for `{...}` starting at *idx*.

    ANY valid `{m}`, `{m,}`, `{,n}`, `{,}`, or `{m,n}` syntax counts as a quantifier (`is_quantifier=True`),
    including no-op `{1}` and `{1,1}`, so nested-quantifier checks cannot be bypassed via `{1,1}`.
    Variable-width `{m,n}` ranges where `hi > lo` and `hi >= 2` are treated as `is_unbounded=True`
    so polynomial $O(N^k)$ ReDoS chains (e.g., `.{0,500}.{0,500}...`) are rejected.
    """
    end = pattern.find("}", idx + 1)
    if end == -1:
        return False, 0, None, False, False, idx
    body = pattern[idx + 1 : end]
    if "," in body:
        parts = body.split(",", 1)
        lo_s, hi_s = parts[0], parts[1]
        lo_ok = lo_s == "" or (lo_s.isascii() and lo_s.isdigit())
        hi_ok = hi_s == "" or (hi_s.isascii() and hi_s.isdigit())
        if lo_ok and hi_ok:
            lo = int(lo_s) if lo_s else 0
            if lo > _MAX_REGEX_REPEAT:
                raise CelEvalError(f"CEL regex quantifier bound exceeds maximum ({_MAX_REGEX_REPEAT})")
            if hi_s == "":
                hi: int | None = None
                is_unbounded = True
            else:
                hi = int(hi_s)
                if hi > _MAX_REGEX_REPEAT:
                    raise CelEvalError(f"CEL regex quantifier bound exceeds maximum ({_MAX_REGEX_REPEAT})")
                is_unbounded = hi > lo and hi >= 2
            return True, lo, hi, is_unbounded, (lo == 0), end
    if body.isascii() and body.isdigit():
        lo = int(body)
        if lo > _MAX_REGEX_REPEAT:
            raise CelEvalError(f"CEL regex quantifier bound exceeds maximum ({_MAX_REGEX_REPEAT})")
        return True, lo, lo, False, (lo == 0), end
    return False, 0, None, False, False, idx


def _parse_brace_quantifier(pattern: str, idx: int) -> tuple[bool, bool, bool, int]:
    is_q, _lo, _hi, is_unbounded, is_optional, end_idx = _parse_brace_quantifier_bounds(pattern, idx)
    return is_q, is_unbounded, is_optional, end_idx


def _consume_quantifier_bounds(pattern: str, idx: int) -> tuple[bool, int, int | None, bool, bool, int]:
    """Consume an optional regex quantifier (+ lazy/possessive modifier) starting at *idx*.

    Returns `(has_quantifier, lo, hi, is_unbounded, is_optional, next_idx)`.
    """
    n = len(pattern)
    if idx >= n:
        return False, 1, 1, False, False, idx
    ch = pattern[idx]
    if ch == "*":
        end = idx + 1
        has_q, lo, hi, is_unbounded, is_optional = True, 0, None, True, True
    elif ch == "+":
        end = idx + 1
        has_q, lo, hi, is_unbounded, is_optional = True, 1, None, True, False
    elif ch == "?":
        end = idx + 1
        has_q, lo, hi, is_unbounded, is_optional = True, 0, 1, False, True
    elif ch == "{":
        is_q, lo, hi, is_unbounded, is_optional, brace_end = _parse_brace_quantifier_bounds(pattern, idx)
        if not is_q or brace_end <= idx:
            return False, 1, 1, False, False, idx
        has_q = True
        end = brace_end + 1
    else:
        return False, 1, 1, False, False, idx

    # Optional lazy (`?`) modifier; possessive (`+`) modifiers are rejected (RE2/CEL parity)
    if end < n:
        if pattern[end] == "?":
            end += 1
        elif pattern[end] == "+":
            raise CelEvalError("Possessive quantifiers are not permitted in CEL regex patterns")
    return has_q, lo, hi, is_unbounded, is_optional, end


def _consume_quantifier(pattern: str, idx: int) -> tuple[bool, bool, bool, int]:
    """Consume an optional regex quantifier (+ lazy/possessive modifier) starting at *idx*.

    Returns `(has_quantifier, is_unbounded, is_optional, next_idx)`.
    """
    has_q, _lo, _hi, is_unbounded, is_optional, end = _consume_quantifier_bounds(pattern, idx)
    return has_q, is_unbounded, is_optional, end


def _flat_alternation_unsafe(branch_atoms_list: list[list[str]]) -> bool:
    """Validate that a flat quantified alternation has disjoint, non-wildcard first atoms."""
    if any(len(atoms) == 0 for atoms in branch_atoms_list):
        return True
    if len(branch_atoms_list) <= 1:
        return False
    for atoms in branch_atoms_list:
        for atom in atoms:
            if atom.startswith(("dot:", "broad:", "cls:", "anchor:")):
                return True
    first_atoms = [atoms[0] for atoms in branch_atoms_list]
    return len(set(first_atoms)) != len(first_atoms)


_MAX_OPTIONAL_QUANTIFIERS = 8
_CONTROL_ESCAPES = {
    "a": "\a",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


@dataclass
class _RegexFrame:
    start_idx: int
    has_any_q: bool = False
    has_nested_group: bool = False
    has_alt: bool = False
    branch_atoms_list: list[list[str]] | None = None
    cur_atoms: list[str] | None = None
    branch_unbounded: int = 0
    branch_dot_unbounded: int = 0
    branch_optional: int = 0
    ambiguous_alts: int = 0
    group_max_unbounded: int = 0
    group_max_dot_unbounded: int = 0
    group_max_optional: int = 0
    group_max_ambiguous_alts: int = 0
    prev_unbounded_atom: str | None = None
    branch_starts_unbounded: bool = False
    branch_ends_unbounded: bool = False
    branch_can_be_empty: bool = True
    group_starts_unbounded: bool = False
    group_ends_unbounded: bool = False
    group_can_be_empty: bool = False

    def __post_init__(self) -> None:
        if self.branch_atoms_list is None:
            self.branch_atoms_list = []
        if self.cur_atoms is None:
            self.cur_atoms = []

    def finish_branch(self) -> None:
        assert self.branch_atoms_list is not None and self.cur_atoms is not None
        self.branch_atoms_list.append(self.cur_atoms)
        if self.branch_unbounded > self.group_max_unbounded:
            self.group_max_unbounded = self.branch_unbounded
        if self.branch_dot_unbounded > self.group_max_dot_unbounded:
            self.group_max_dot_unbounded = self.branch_dot_unbounded
        if self.branch_optional > self.group_max_optional:
            self.group_max_optional = self.branch_optional
        if self.ambiguous_alts > self.group_max_ambiguous_alts:
            self.group_max_ambiguous_alts = self.ambiguous_alts
        if self.branch_starts_unbounded:
            self.group_starts_unbounded = True
        if self.branch_ends_unbounded:
            self.group_ends_unbounded = True
        if self.branch_can_be_empty:
            self.group_can_be_empty = True

    def reset_branch(self) -> None:
        self.cur_atoms = []
        self.branch_unbounded = 0
        self.branch_dot_unbounded = 0
        self.branch_optional = 0
        self.ambiguous_alts = 0
        self.prev_unbounded_atom = None
        self.branch_starts_unbounded = False
        self.branch_ends_unbounded = False
        self.branch_can_be_empty = True


def _validate_safe_regex(pattern: str) -> re.Pattern[str]:
    if len(pattern) > _MAX_REGEX_PATTERN_LEN:
        raise CelEvalError(f"CEL regex pattern exceeds maximum length ({_MAX_REGEX_PATTERN_LEN})")

    stack: list[_RegexFrame] = [_RegexFrame(start_idx=0)]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                break
            esc = pattern[i + 1]
            if esc in "123456789":
                raise CelEvalError("Backreferences are not permitted in CEL regex patterns")
            if esc == "0":
                raise CelEvalError("Octal escapes are not permitted in CEL regex patterns")
            if esc in ("x", "u", "U", "N"):
                raise CelEvalError("Hex and Unicode escapes are not permitted in CEL regex patterns")
            if esc == "g" and i + 2 < n and (pattern[i + 2] in ("<", "'") or pattern[i + 2].isdigit()):
                raise CelEvalError("Backreferences are not permitted in CEL regex patterns")
            is_anchor_esc = esc in ("b", "B", "A", "Z")
            is_broad = esc in ("w", "W", "d", "D", "s", "S")
            atom = pattern[i : i + 2]
            if is_anchor_esc:
                atom_tag = f"anchor:{atom}"
            elif is_broad:
                atom_tag = f"broad:{esc}"
            elif esc in _CONTROL_ESCAPES:
                atom_tag = f"lit:{_CONTROL_ESCAPES[esc]}"
            elif esc not in ".^$*+?{}[]()|\\dDsSwWbBAZ" or esc in "{}]":
                atom_tag = f"lit:{esc}"
            else:
                atom_tag = f"esc:{esc}"
            i += 2
            q_has, q_unbounded, q_optional, next_i = _consume_quantifier(pattern, i)
            frame = stack[-1]
            assert frame.cur_atoms is not None
            frame.cur_atoms.append(atom_tag)
            if q_has:
                frame.has_any_q = True
            if q_optional:
                frame.branch_optional += 1
                if frame.branch_optional > _MAX_OPTIONAL_QUANTIFIERS:
                    raise CelEvalError("Unsafe multi-optional ReDoS pattern rejected")
            if q_unbounded:
                if frame.prev_unbounded_atom is not None:
                    raise CelEvalError("Unsafe chained-quantifier ReDoS pattern rejected")
                frame.branch_unbounded += 1
                if is_broad:
                    frame.branch_dot_unbounded += 1
                    if frame.branch_dot_unbounded >= 2:
                        raise CelEvalError("Unsafe multi-wildcard ReDoS pattern rejected")
                if frame.branch_unbounded >= 3:
                    raise CelEvalError("Unsafe multi-quantifier ReDoS pattern rejected")
                frame.prev_unbounded_atom = atom
                if frame.branch_can_be_empty:
                    frame.branch_starts_unbounded = True
                frame.branch_ends_unbounded = True
            elif not q_optional and not is_anchor_esc:
                frame.prev_unbounded_atom = None
                frame.branch_ends_unbounded = False
                frame.branch_can_be_empty = False
            if frame.branch_unbounded >= 2 and frame.branch_optional > 2:
                raise CelEvalError("Unsafe multi-quantifier optional ReDoS pattern rejected")
            i = next_i
            continue

        if ch == "[":
            cls_start = i
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\":
                    if j + 1 < n and pattern[j + 1] in ("x", "u", "U", "N", "0", "1", "2", "3", "4", "5", "6", "7"):
                        raise CelEvalError(
                            "Hex, Unicode, and octal escapes are not permitted in CEL regex patterns"
                        )
                    j += 2
                else:
                    j += 1
            if j >= n:
                raise CelEvalError("Unterminated character class in CEL regex pattern")
            atom = pattern[cls_start : j + 1]
            i = j + 1
            q_has, q_unbounded, q_optional, next_i = _consume_quantifier(pattern, i)
            frame = stack[-1]
            assert frame.cur_atoms is not None
            frame.cur_atoms.append(f"cls:{atom}")
            if q_has:
                frame.has_any_q = True
            if q_optional:
                frame.branch_optional += 1
                if frame.branch_optional > _MAX_OPTIONAL_QUANTIFIERS:
                    raise CelEvalError("Unsafe multi-optional ReDoS pattern rejected")
            if q_unbounded:
                if frame.prev_unbounded_atom is not None:
                    raise CelEvalError("Unsafe chained-quantifier ReDoS pattern rejected")
                frame.branch_unbounded += 1
                if frame.branch_unbounded >= 3:
                    raise CelEvalError("Unsafe multi-quantifier ReDoS pattern rejected")
                frame.prev_unbounded_atom = atom
                if frame.branch_can_be_empty:
                    frame.branch_starts_unbounded = True
                frame.branch_ends_unbounded = True
            elif not q_optional:
                frame.prev_unbounded_atom = None
                frame.branch_ends_unbounded = False
                frame.branch_can_be_empty = False
            if frame.branch_unbounded >= 2 and frame.branch_optional > 2:
                raise CelEvalError("Unsafe multi-quantifier optional ReDoS pattern rejected")
            i = next_i
            continue

        if ch == "(":
            stack.append(_RegexFrame(start_idx=i))
            if i + 1 < n and pattern[i + 1] == "?":
                if i + 2 < n and pattern[i + 2] in ("=", "!"):
                    raise CelEvalError("Lookaround assertions are not permitted in CEL regex patterns")
                if i + 3 < n and pattern[i + 2] == "<" and pattern[i + 3] in ("=", "!"):
                    raise CelEvalError("Lookaround assertions are not permitted in CEL regex patterns")
                if i + 2 < n and pattern[i + 2] in (">", "(", "|", "#"):
                    raise CelEvalError("Unsupported regex group construct in CEL regex patterns")
                if pattern.startswith("(?P=", i):
                    raise CelEvalError("Backreferences are not permitted in CEL regex patterns")
                if pattern.startswith("(?P<", i):
                    name_end = pattern.find(">", i + 4)
                    if name_end <= i + 4:
                        raise CelEvalError("Malformed named group in CEL regex pattern")
                    i = name_end + 1
                    continue
                if i + 2 < n and pattern[i + 2] == ":":
                    i += 3
                    continue
                raise CelEvalError("Unsupported regex extension construct in CEL regex patterns")
            i += 1
            continue

        if ch == ")":
            if len(stack) <= 1:
                raise CelEvalError("Unbalanced ')' in CEL regex pattern")
            frame = stack.pop()
            frame.finish_branch()
            assert frame.branch_atoms_list is not None
            group_text = pattern[frame.start_idx : i + 1]
            i += 1
            outer_q, outer_unbounded, outer_optional, next_i = _consume_quantifier(pattern, i)
            unquantified_ambig_alt = False
            if outer_q:
                if frame.has_nested_group:
                    raise CelEvalError("Unsafe nested-group quantified ReDoS pattern rejected")
                if frame.has_any_q:
                    raise CelEvalError("Unsafe nested-quantifier ReDoS pattern rejected")
                if frame.has_alt and _flat_alternation_unsafe(frame.branch_atoms_list):
                    raise CelEvalError("Unsafe quantified alternation ReDoS pattern rejected")
            elif frame.has_alt and (
                frame.group_can_be_empty or _flat_alternation_unsafe(frame.branch_atoms_list)
            ):
                unquantified_ambig_alt = True
            parent = stack[-1]
            assert parent.cur_atoms is not None
            parent.cur_atoms.append(f"grp:{group_text}")
            parent.has_nested_group = True
            if frame.has_any_q or outer_q:
                parent.has_any_q = True

            eff_unbounded = (
                1 if (outer_unbounded and frame.group_max_unbounded == 0) else frame.group_max_unbounded
            )
            parent.branch_unbounded += eff_unbounded
            parent.branch_dot_unbounded += frame.group_max_dot_unbounded
            parent.branch_optional += (
                frame.group_max_optional
                + (1 if outer_optional else 0)
                + (1 if unquantified_ambig_alt else 0)
            )
            parent.ambiguous_alts += frame.group_max_ambiguous_alts + (1 if unquantified_ambig_alt else 0)
            if parent.ambiguous_alts > _MAX_AMBIGUOUS_ALTS:
                raise CelEvalError("Unsafe multi-alternation ReDoS pattern rejected")
            if parent.branch_optional > _MAX_OPTIONAL_QUANTIFIERS:
                raise CelEvalError("Unsafe multi-optional ReDoS pattern rejected")
            if parent.branch_dot_unbounded >= 2:
                raise CelEvalError("Unsafe multi-wildcard ReDoS pattern rejected")
            if parent.branch_unbounded >= 3:
                raise CelEvalError("Unsafe multi-quantifier ReDoS pattern rejected")
            if parent.branch_unbounded >= 2 and parent.branch_optional > 2:
                raise CelEvalError("Unsafe multi-quantifier optional ReDoS pattern rejected")

            if (outer_unbounded or frame.group_starts_unbounded) and parent.prev_unbounded_atom is not None:
                raise CelEvalError("Unsafe chained-quantifier ReDoS pattern rejected")

            if outer_unbounded or frame.group_ends_unbounded:
                parent.prev_unbounded_atom = group_text
                if parent.branch_can_be_empty:
                    parent.branch_starts_unbounded = True
                parent.branch_ends_unbounded = True
            elif not outer_optional and not frame.group_can_be_empty:
                parent.prev_unbounded_atom = None
                parent.branch_ends_unbounded = False
                parent.branch_can_be_empty = False
            i = next_i
            continue

        if ch == "|":
            frame = stack[-1]
            frame.has_alt = True
            frame.finish_branch()
            frame.reset_branch()
            i += 1
            continue

        if ch in ("^", "$"):
            assert stack[-1].cur_atoms is not None
            stack[-1].cur_atoms.append(f"anchor:{ch}")
            i += 1
            continue

        if ch in ("*", "+", "?", "{"):
            # Unattached quantifier (or invalid syntax): let re.compile fail cleanly if malformed
            if ch == "{":
                is_q, _, _, brace_end = _parse_brace_quantifier(pattern, i)
                if is_q and brace_end > i:
                    raise CelEvalError("Unattached quantifier in CEL regex pattern")
            else:
                raise CelEvalError("Unattached quantifier in CEL regex pattern")

        atom = ch
        is_dot = ch == "."
        i += 1
        q_has, q_unbounded, q_optional, next_i = _consume_quantifier(pattern, i)
        frame = stack[-1]
        assert frame.cur_atoms is not None
        frame.cur_atoms.append("dot:." if is_dot else f"lit:{atom}")
        if q_has:
            frame.has_any_q = True
        if q_optional:
            frame.branch_optional += 1
            if frame.branch_optional > _MAX_OPTIONAL_QUANTIFIERS:
                raise CelEvalError("Unsafe multi-optional ReDoS pattern rejected")
        if q_unbounded:
            if frame.prev_unbounded_atom is not None:
                raise CelEvalError("Unsafe chained-quantifier ReDoS pattern rejected")
            frame.branch_unbounded += 1
            if is_dot:
                frame.branch_dot_unbounded += 1
                if frame.branch_dot_unbounded >= 2:
                    raise CelEvalError("Unsafe multi-wildcard ReDoS pattern rejected")
            if frame.branch_unbounded >= 3:
                raise CelEvalError("Unsafe multi-quantifier ReDoS pattern rejected")
            frame.prev_unbounded_atom = atom
            if frame.branch_can_be_empty:
                frame.branch_starts_unbounded = True
            frame.branch_ends_unbounded = True
        elif not q_optional:
            frame.prev_unbounded_atom = None
            frame.branch_ends_unbounded = False
            frame.branch_can_be_empty = False
        if frame.branch_unbounded >= 2 and frame.branch_optional > 2:
            raise CelEvalError("Unsafe multi-quantifier optional ReDoS pattern rejected")
        i = next_i

    if len(stack) != 1:
        raise CelEvalError("Unbalanced '(' in CEL regex pattern")

    try:
        return re.compile(pattern)
    except re.error as exc:
        raise CelEvalError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Linear-Time O(|P| * |S|) Thompson NFA Regex Engine for CEL `.matches()`
# ---------------------------------------------------------------------------

_OP_MATCH = 0
_OP_SPLIT = 1
_OP_JUMP = 2
_OP_ANCHOR = 3
_OP_LIT = 4
_OP_DOT = 5
_OP_CHAR = 6


def _is_digit(ch: str) -> bool:
    return ch.isdecimal()


def _is_not_digit(ch: str) -> bool:
    return not ch.isdecimal()


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _is_not_word_char(ch: str) -> bool:
    return not (ch.isalnum() or ch == "_")


def _is_space(ch: str) -> bool:
    return ch.isspace()


def _is_not_space(ch: str) -> bool:
    return not ch.isspace()


@dataclass(frozen=True)
class _ReEmpty:
    pass


@dataclass(frozen=True)
class _ReLit:
    ch: str


@dataclass(frozen=True)
class _ReDot:
    pass


@dataclass(frozen=True)
class _ReChar:
    pred: Callable[[str], bool]


@dataclass(frozen=True)
class _ReAnchor:
    kind: str


@dataclass(frozen=True)
class _ReSeq:
    items: tuple[Any, ...]


@dataclass(frozen=True)
class _ReAlt:
    branches: tuple[Any, ...]


@dataclass(frozen=True)
class _ReRepeat:
    node: Any
    lo: int
    hi: int | None


def _is_anchored_start(node: Any) -> bool:
    if isinstance(node, _ReAnchor):
        return node.kind in ("^", "A")
    if isinstance(node, _ReSeq):
        return bool(node.items) and _is_anchored_start(node.items[0])
    if isinstance(node, _ReAlt):
        return bool(node.branches) and all(_is_anchored_start(b) for b in node.branches)
    if isinstance(node, _ReRepeat):
        return node.lo >= 1 and _is_anchored_start(node.node)
    return False


class _RegexNfaParser:
    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.n = len(pattern)
        self.pos = 0

    def parse(self) -> Any:
        node = self._parse_alt()
        if self.pos != self.n:
            raise CelEvalError(f"Unexpected regex character at {self.pos}")
        return node

    def _parse_alt(self) -> Any:
        branches = [self._parse_seq()]
        while self.pos < self.n and self.pattern[self.pos] == "|":
            self.pos += 1
            branches.append(self._parse_seq())
        if len(branches) == 1:
            return branches[0]
        return _ReAlt(tuple(branches))

    def _parse_seq(self) -> Any:
        items: list[Any] = []
        while self.pos < self.n and self.pattern[self.pos] not in ("|", ")"):
            items.append(self._parse_factor())
        if not items:
            return _ReEmpty()
        if len(items) == 1:
            return items[0]
        return _ReSeq(tuple(items))

    def _parse_factor(self) -> Any:
        atom, is_grouped = self._parse_atom()
        if isinstance(atom, _ReAnchor) and not is_grouped:
            return atom
        has_q, lo, hi, _unb, _opt, next_pos = _consume_quantifier_bounds(self.pattern, self.pos)
        if has_q:
            self.pos = next_pos
            return _ReRepeat(atom, lo, hi)
        return atom

    def _parse_atom(self) -> tuple[Any, bool]:
        ch = self.pattern[self.pos]
        if ch == "(":
            if self.pattern.startswith("(?:", self.pos):
                self.pos += 3
            elif self.pattern.startswith("(?P<", self.pos):
                name_end = self.pattern.find(">", self.pos + 4)
                if name_end <= self.pos + 4:
                    raise CelEvalError("Malformed named group in CEL regex pattern")
                self.pos = name_end + 1
            else:
                self.pos += 1
            inner = self._parse_alt()
            if self.pos >= self.n or self.pattern[self.pos] != ")":
                raise CelEvalError("Unbalanced '(' in CEL regex pattern")
            self.pos += 1
            return inner, True
        if ch == "[":
            return self._parse_char_class(), False
        if ch == "^":
            self.pos += 1
            return _ReAnchor("^"), False
        if ch == "$":
            self.pos += 1
            return _ReAnchor("$"), False
        if ch == ".":
            self.pos += 1
            return _ReDot(), False
        if ch == "\\":
            if self.pos + 1 >= self.n:
                raise CelEvalError("Trailing backslash in CEL regex pattern")
            esc = self.pattern[self.pos + 1]
            self.pos += 2
            if esc in ("A", "Z", "b", "B"):
                return _ReAnchor(esc), False
            if esc == "d":
                return _ReChar(_is_digit), False
            if esc == "D":
                return _ReChar(_is_not_digit), False
            if esc == "w":
                return _ReChar(_is_word_char), False
            if esc == "W":
                return _ReChar(_is_not_word_char), False
            if esc == "s":
                return _ReChar(_is_space), False
            if esc == "S":
                return _ReChar(_is_not_space), False
            if esc in _CONTROL_ESCAPES:
                return _ReLit(_CONTROL_ESCAPES[esc]), False
            return _ReLit(esc), False
        self.pos += 1
        return _ReLit(ch), False

    def _read_cls_token(self) -> tuple[str, Any]:
        if self.pattern[self.pos] == "\\":
            if self.pos + 1 >= self.n:
                raise CelEvalError("Unterminated escape in character class")
            esc = self.pattern[self.pos + 1]
            self.pos += 2
            if esc == "d":
                return ("PRED", _is_digit)
            if esc == "D":
                return ("PRED", _is_not_digit)
            if esc == "w":
                return ("PRED", _is_word_char)
            if esc == "W":
                return ("PRED", _is_not_word_char)
            if esc == "s":
                return ("PRED", _is_space)
            if esc == "S":
                return ("PRED", _is_not_space)
            if esc == "b":
                return ("CHAR", "\b")
            if esc in _CONTROL_ESCAPES:
                return ("CHAR", _CONTROL_ESCAPES[esc])
            return ("CHAR", esc)
        ch = self.pattern[self.pos]
        self.pos += 1
        return ("CHAR", ch)

    def _parse_char_class(self) -> _ReChar:
        self.pos += 1  # skip '['
        negated = False
        if self.pos < self.n and self.pattern[self.pos] == "^":
            negated = True
            self.pos += 1
        chars: set[str] = set()
        ranges: list[tuple[int, int]] = []
        shorthands: list[Callable[[str], bool]] = []
        first = True
        while self.pos < self.n and (first or self.pattern[self.pos] != "]"):
            first = False
            kind, val = self._read_cls_token()
            if (
                kind == "CHAR"
                and self.pos + 1 < self.n
                and self.pattern[self.pos] == "-"
                and self.pattern[self.pos + 1] != "]"
            ):
                saved_pos = self.pos
                self.pos += 1  # skip '-'
                kind2, val2 = self._read_cls_token()
                if kind2 == "CHAR":
                    ranges.append((ord(val), ord(val2)))
                    continue
                self.pos = saved_pos
            if kind == "CHAR":
                chars.add(val)
            else:
                shorthands.append(val)
        if self.pos >= self.n or self.pattern[self.pos] != "]":
            raise CelEvalError("Unterminated character class in CEL regex pattern")
        self.pos += 1

        frozen_chars = frozenset(chars)
        frozen_ranges = tuple(ranges)
        frozen_shorthands = tuple(shorthands)

        def _match_slow(c: str) -> bool:
            o = ord(c)
            hit = (
                c in frozen_chars
                or any(lo <= o <= hi for lo, hi in frozen_ranges)
                or any(fn(c) for fn in frozen_shorthands)
            )
            return not hit if negated else hit

        ascii_table = tuple(_match_slow(chr(code)) for code in range(256))

        def _match_fast(c: str) -> bool:
            o = ord(c)
            if o < 256:
                return ascii_table[o]
            return _match_slow(c)

        return _ReChar(_match_fast)


class _CompiledNFA:
    __slots__ = (
        "ops",
        "out1",
        "out2",
        "arg",
        "start",
        "anchored_start",
        "num_consuming",
        "start_mask",
        "step_masks",
        "ascii_accept",
        "dot_mask",
        "non_ascii_lit",
        "pred_masks",
        "anchor_kinds",
        "anchor_steps",
        "anchor_mask",
        "match_bit",
        "delta_shifts",
        "fallback_mask",
    )

    def __init__(
        self,
        ops: tuple[int, ...],
        out1: tuple[int, ...],
        out2: tuple[int, ...],
        arg: tuple[Any, ...],
        start: int,
        anchored_start: bool,
    ) -> None:
        self.ops = ops
        self.out1 = out1
        self.out2 = out2
        self.arg = arg
        self.start = start
        self.anchored_start = anchored_start

        n_raw = len(ops)
        consuming_states: list[int] = []
        anchor_states: list[int] = []
        match_states: list[int] = []
        for s, op in enumerate(ops):
            if op in (_OP_LIT, _OP_DOT, _OP_CHAR):
                consuming_states.append(s)
            elif op == _OP_ANCHOR:
                anchor_states.append(s)
            elif op == _OP_MATCH:
                match_states.append(s)

        num_c = len(consuming_states)
        num_a = len(anchor_states)
        self.num_consuming = num_c
        match_bit = 1 << (num_c + num_a)
        self.match_bit = match_bit
        self.anchor_mask = ((1 << num_a) - 1) << num_c

        state_to_bit = [0] * n_raw
        for idx, s in enumerate(consuming_states):
            state_to_bit[s] = 1 << idx
        for idx, s in enumerate(anchor_states):
            state_to_bit[s] = 1 << (num_c + idx)
        for s in match_states:
            state_to_bit[s] = match_bit

        # Iterative Tarjan SCC over _OP_JUMP / _OP_SPLIT for O(N) cycle-safe static closures
        index = [-1] * n_raw
        low = [0] * n_raw
        on_stack = [False] * n_raw
        t_stack: list[int] = []
        node_mask = [0] * n_raw
        cur_idx = 0

        for r in range(n_raw):
            if ops[r] not in (_OP_JUMP, _OP_SPLIT):
                node_mask[r] = state_to_bit[r]

        for root in range(n_raw):
            if index[root] != -1 or ops[root] not in (_OP_JUMP, _OP_SPLIT):
                continue
            call_stack: list[list[int]] = [[root, 0]]
            index[root] = low[root] = cur_idx
            cur_idx += 1
            on_stack[root] = True
            t_stack.append(root)
            while call_stack:
                u, child_i = call_stack[-1]
                op = ops[u]
                if child_i == 0 or (child_i == 1 and op == _OP_SPLIT):
                    nxt = out1[u] if child_i == 0 else out2[u]
                    call_stack[-1][1] = child_i + 1
                    if nxt >= 0 and ops[nxt] in (_OP_JUMP, _OP_SPLIT):
                        if index[nxt] == -1:
                            index[nxt] = low[nxt] = cur_idx
                            cur_idx += 1
                            on_stack[nxt] = True
                            t_stack.append(nxt)
                            call_stack.append([nxt, 0])
                        elif on_stack[nxt] and index[nxt] < low[u]:
                            low[u] = index[nxt]
                else:
                    call_stack.pop()
                    if call_stack:
                        parent = call_stack[-1][0]
                        if low[u] < low[parent]:
                            low[parent] = low[u]
                    if low[u] == index[u]:
                        scc: list[int] = []
                        while True:
                            w = t_stack.pop()
                            on_stack[w] = False
                            scc.append(w)
                            if w == u:
                                break
                        mask = 0
                        for w in scc:
                            v1 = out1[w]
                            if v1 >= 0 and not on_stack[v1]:
                                mask |= node_mask[v1]
                            if ops[w] == _OP_SPLIT:
                                v2 = out2[w]
                                if v2 >= 0 and not on_stack[v2]:
                                    mask |= node_mask[v2]
                        for w in scc:
                            node_mask[w] = mask

        self.start_mask = node_mask[start] if start >= 0 else 0
        c_steps = [node_mask[out1[s]] if out1[s] >= 0 else 0 for s in consuming_states]
        self.step_masks = tuple(c_steps)
        self.anchor_kinds = tuple(arg[s] for s in anchor_states)
        self.anchor_steps = tuple(node_mask[out1[s]] if out1[s] >= 0 else 0 for s in anchor_states)

        ascii_accept = [0] * 256
        dot_mask = 0
        non_ascii_lit: dict[str, int] = {}
        pred_states: dict[Callable[[str], bool], int] = {}
        for idx, s in enumerate(consuming_states):
            bit = 1 << idx
            op = ops[s]
            if op == _OP_LIT:
                ch = arg[s]
                o = ord(ch)
                if o < 256:
                    ascii_accept[o] |= bit
                else:
                    non_ascii_lit[ch] = non_ascii_lit.get(ch, 0) | bit
            elif op == _OP_DOT:
                dot_mask |= bit
            else:
                pred = arg[s]
                pred_states[pred] = pred_states.get(pred, 0) | bit

        for code in range(256):
            m = ascii_accept[code]
            if code != 10:
                m |= dot_mask
            ch = chr(code)
            for pred, pmask in pred_states.items():
                if pred(ch):
                    m |= pmask
            ascii_accept[code] = m

        self.ascii_accept = tuple(ascii_accept)
        self.dot_mask = dot_mask
        self.non_ascii_lit = non_ascii_lit
        self.pred_masks = tuple(pred_states.items())

        # Extract frequent forward bit-shifts (delta_shifts) to accelerate linear repeat chains
        candidates: dict[int, tuple[int, ...]] = {}
        delta_counts: dict[int, int] = {}
        fallback_mask = 0
        for idx, sm in enumerate(c_steps):
            if sm == 0:
                continue
            if sm.bit_count() <= 32:
                ds: list[int] = []
                rem = sm
                ok = True
                while rem:
                    lsb = rem & -rem
                    rem ^= lsb
                    j = lsb.bit_length() - 1
                    d = j - idx
                    if d <= 0 or d > 64:
                        ok = False
                        break
                    ds.append(d)
                if ok:
                    candidates[idx] = tuple(ds)
                    for d in ds:
                        delta_counts[d] = delta_counts.get(d, 0) + 1
                    continue
            fallback_mask |= 1 << idx

        top_deltas = sorted(
            (d for d, cnt in delta_counts.items() if cnt >= 8),
            key=lambda d: (-delta_counts[d], d),
        )[:32]
        chosen_deltas = set(top_deltas)
        delta_masks: dict[int, int] = {d: 0 for d in top_deltas}
        for idx, ds in candidates.items():
            if all(d in chosen_deltas for d in ds):
                bit = 1 << idx
                for d in ds:
                    delta_masks[d] |= bit
            else:
                fallback_mask |= 1 << idx

        self.delta_shifts = tuple((d, m) for d, m in delta_masks.items() if m)
        self.fallback_mask = fallback_mask

    def _resolve_anchors(self, mask: int, text: str, pos: int, n: int) -> int:
        anchor_mask = self.anchor_mask
        num_c = self.num_consuming
        anchor_kinds = self.anchor_kinds
        anchor_steps = self.anchor_steps
        seen_a = 0
        pending = mask & anchor_mask
        mask &= ~anchor_mask
        boundary_known = False
        is_boundary = False
        is_non_boundary = False
        while pending:
            seen_a |= pending
            rem = pending
            pending = 0
            while rem:
                lsb = rem & -rem
                rem ^= lsb
                a_idx = lsb.bit_length() - 1 - num_c
                kind = anchor_kinds[a_idx]
                if kind in ("^", "A"):
                    ok = pos == 0
                elif kind == "$":
                    ok = pos == n or (pos == n - 1 and text[pos] == "\n")
                elif kind == "Z":
                    ok = pos == n
                else:
                    if not boundary_known:
                        prev_w = pos > 0 and _is_word_char(text[pos - 1])
                        curr_w = pos < n and _is_word_char(text[pos])
                        is_boundary = prev_w != curr_w
                        is_non_boundary = n > 0 and (prev_w == curr_w)
                        boundary_known = True
                    ok = is_boundary if kind == "b" else is_non_boundary
                if ok:
                    step = anchor_steps[a_idx]
                    mask |= step & ~anchor_mask
                    pending |= (step & anchor_mask) & ~seen_a
        return mask

    def search(self, text: str) -> bool:
        n = len(text)
        anchor_mask = self.anchor_mask
        match_bit = self.match_bit
        start_mask = self.start_mask
        anchored = self.anchored_start

        curr = start_mask
        if curr & anchor_mask:
            curr = self._resolve_anchors(curr, text, 0, n)
        if curr & match_bit:
            return True

        ascii_accept = self.ascii_accept
        delta_shifts = self.delta_shifts
        fallback_mask = self.fallback_mask
        step_masks = self.step_masks
        dot_mask = self.dot_mask
        non_ascii_lit = self.non_ascii_lit
        pred_masks = self.pred_masks
        dfa: dict[tuple[int, int], int] = {}

        for pos in range(n):
            if not curr and anchored:
                return False
            ch = text[pos]
            code = ord(ch)
            if code < 256:
                key = (curr, code)
                cached = dfa.get(key)
                if cached is not None:
                    curr = cached
                    continue
                matched = curr & ascii_accept[code]
                nxt = 0 if anchored else start_mask
                if matched:
                    for d, m in delta_shifts:
                        sub = matched & m
                        if sub:
                            nxt |= sub << d
                    rem = matched & fallback_mask
                    while rem:
                        lsb = rem & -rem
                        rem ^= lsb
                        nxt |= step_masks[lsb.bit_length() - 1]
                if nxt & anchor_mask:
                    nxt = self._resolve_anchors(nxt, text, pos + 1, n)
                    if nxt & match_bit:
                        return True
                else:
                    if nxt & match_bit:
                        return True
                    if len(dfa) < 4096:
                        dfa[key] = nxt
                curr = nxt
            else:
                accept_mask = dot_mask | non_ascii_lit.get(ch, 0)
                for pred, pmask in pred_masks:
                    if (curr & pmask) and pred(ch):
                        accept_mask |= pmask
                matched = curr & accept_mask
                nxt = 0 if anchored else start_mask
                if matched:
                    for d, m in delta_shifts:
                        sub = matched & m
                        if sub:
                            nxt |= sub << d
                    rem = matched & fallback_mask
                    while rem:
                        lsb = rem & -rem
                        rem ^= lsb
                        nxt |= step_masks[lsb.bit_length() - 1]
                if nxt & anchor_mask:
                    nxt = self._resolve_anchors(nxt, text, pos + 1, n)
                if nxt & match_bit:
                    return True
                curr = nxt

        return False


def _compile_ast_to_nfa(root: Any) -> _CompiledNFA:
    ops: list[int] = []
    out1: list[int] = []
    out2: list[int] = []
    arg: list[Any] = []

    def _emit(op: int, o1: int = -1, o2: int = -1, val: Any = None) -> int:
        if len(ops) >= _MAX_NFA_STATES:
            raise CelEvalError("CEL regex NFA exceeds maximum state count")
        idx = len(ops)
        ops.append(op)
        out1.append(o1)
        out2.append(o2)
        arg.append(val)
        return idx

    def _patch(exits: list[tuple[int, int]], target: int) -> None:
        for s, slot in exits:
            if slot == 1:
                out1[s] = target
            else:
                out2[s] = target

    def _compile(node: Any) -> tuple[int, list[tuple[int, int]]]:
        if isinstance(node, _ReEmpty):
            s = _emit(_OP_JUMP)
            return s, [(s, 1)]
        if isinstance(node, _ReLit):
            s = _emit(_OP_LIT, val=node.ch)
            return s, [(s, 1)]
        if isinstance(node, _ReDot):
            s = _emit(_OP_DOT)
            return s, [(s, 1)]
        if isinstance(node, _ReChar):
            s = _emit(_OP_CHAR, val=node.pred)
            return s, [(s, 1)]
        if isinstance(node, _ReAnchor):
            s = _emit(_OP_ANCHOR, val=node.kind)
            return s, [(s, 1)]
        if isinstance(node, _ReSeq):
            if not node.items:
                s = _emit(_OP_JUMP)
                return s, [(s, 1)]
            entry, exits = _compile(node.items[0])
            for sub in node.items[1:]:
                se, sx = _compile(sub)
                _patch(exits, se)
                exits = sx
            return entry, exits
        if isinstance(node, _ReAlt):
            cur_entry, cur_exits = _compile(node.branches[0])
            for br in node.branches[1:]:
                be, bx = _compile(br)
                sp = _emit(_OP_SPLIT, o1=cur_entry, o2=be)
                cur_entry = sp
                cur_exits = cur_exits + bx
            return cur_entry, cur_exits
        if isinstance(node, _ReRepeat):
            parts_entry: int | None = None
            parts_exits: list[tuple[int, int]] = []

            def _append_frag(fe: int, fx: list[tuple[int, int]]) -> None:
                nonlocal parts_entry, parts_exits
                if parts_entry is None:
                    parts_entry = fe
                    parts_exits = fx
                else:
                    _patch(parts_exits, fe)
                    parts_exits = fx

            for _ in range(node.lo):
                fe, fx = _compile(node.node)
                _append_frag(fe, fx)
            if node.hi is None:
                be, bx = _compile(node.node)
                sp = _emit(_OP_SPLIT, o1=be, o2=-1)
                _patch(bx, sp)
                _append_frag(sp, [(sp, 2)])
            else:
                opt_cnt = node.hi - node.lo
                if opt_cnt > 0:
                    copies = [_compile(node.node) for _ in range(opt_cnt)]
                    for idx in range(opt_cnt - 1):
                        _patch(copies[idx][1], copies[idx + 1][0])
                    sp_last = _emit(_OP_SPLIT, o1=copies[-1][0], o2=-1)
                    cur_entry = sp_last
                    for idx in range(opt_cnt - 2, -1, -1):
                        cur_entry = _emit(_OP_SPLIT, o1=copies[idx][0], o2=cur_entry)
                    _append_frag(cur_entry, copies[-1][1] + [(sp_last, 2)])
            if parts_entry is None:
                s = _emit(_OP_JUMP)
                return s, [(s, 1)]
            return parts_entry, parts_exits
        raise CelEvalError(f"Unsupported regex AST node: {type(node).__name__}")

    entry, exits = _compile(root)
    match_state = _emit(_OP_MATCH)
    _patch(exits, match_state)
    return _CompiledNFA(
        ops=tuple(ops),
        out1=tuple(out1),
        out2=tuple(out2),
        arg=tuple(arg),
        start=entry,
        anchored_start=_is_anchored_start(root),
    )


@lru_cache(maxsize=512)
def _compile_safe_regex_nfa(pattern: str) -> _CompiledNFA:
    _validate_safe_regex(pattern)
    root = _RegexNfaParser(pattern).parse()
    return _compile_ast_to_nfa(root)


def _nfa_search(pattern: str, text: str) -> bool:
    if len(text) > _MAX_REGEX_INPUT_LEN:
        raise CelEvalError(f"CEL regex input exceeds maximum length ({_MAX_REGEX_INPUT_LEN})")
    return _compile_safe_regex_nfa(pattern).search(text)


def _safe_regex_search(pattern: str, text: str) -> bool:
    return _nfa_search(pattern, text)


def _eval_ast(node: Any, env: Mapping[str, Any]) -> Any:
    if isinstance(node, _LitNode):
        return node.value
    if isinstance(node, _IdentNode):
        if node.name not in env:
            raise CelEvalError(f"Unknown CEL identifier {node.name!r}")
        return env[node.name]
    if isinstance(node, _ListNode):
        return [_eval_ast(e, env) for e in node.elements]
    if isinstance(node, _MapNode):
        return {_eval_ast(k, env): _eval_ast(v, env) for k, v in node.entries}
    if isinstance(node, _UnaryNode):
        val = _eval_ast(node.operand, env)
        if node.op == "!":
            return not bool(val)
        if node.op == "-":
            return -val
        raise CelEvalError(f"Unsupported unary op {node.op!r}")
    if isinstance(node, _AttrNode):
        return _resolve_field(_eval_ast(node.target, env), node.field)
    if isinstance(node, _IndexNode):
        target = _eval_ast(node.target, env)
        idx = _eval_ast(node.index, env)
        if isinstance(target, Mapping):
            return target.get(idx)
        if isinstance(target, (list, tuple, str)) and isinstance(idx, int):
            if 0 <= idx < len(target):
                return target[idx]
            return None
        return None
    if isinstance(node, _TernaryNode):
        return _eval_ast(node.if_true, env) if bool(_eval_ast(node.cond, env)) else _eval_ast(node.if_false, env)
    if isinstance(node, _BinaryNode):
        if node.op == "&&":
            return bool(_eval_ast(node.left, env)) and bool(_eval_ast(node.right, env))
        if node.op == "||":
            return bool(_eval_ast(node.left, env)) or bool(_eval_ast(node.right, env))
        left = _eval_ast(node.left, env)
        right = _eval_ast(node.right, env)
        if node.op == "==":
            return left == right
        if node.op == "!=":
            return left != right
        if node.op == "in":
            if right is None:
                return False
            if isinstance(right, Mapping):
                return left in right
            if isinstance(right, (list, tuple, set, frozenset, str)):
                return left in right
            return False
        if node.op in ("<", "<=", ">", ">="):
            if left is None or right is None:
                return False
            if node.op == "<":
                return left < right
            if node.op == "<=":
                return left <= right
            if node.op == ">":
                return left > right
            return left >= right
        if node.op == "+":
            if isinstance(left, str) or isinstance(right, str):
                return f"{left}{right}"
            return left + right
        if node.op == "-":
            return left - right
        if node.op == "*":
            return left * right
        if node.op == "/":
            if right == 0:
                raise CelEvalError("Division by zero in CEL expression")
            return left / right
        if node.op == "%":
            if right == 0:
                raise CelEvalError("Modulo by zero in CEL expression")
            return left % right
        raise CelEvalError(f"Unsupported binary op {node.op!r}")
    if isinstance(node, _CallNode):
        if node.target is None:
            if node.name == "has" and len(node.args) == 1:
                return _has_field(node.args[0], env)
            args = [_eval_ast(a, env) for a in node.args]
            if node.name == "size" and len(args) == 1:
                v = args[0]
                return 0 if v is None else len(v)
            if node.name == "taint_rank" and len(args) == 1:
                return taint_rank(args[0])
            if node.name == "string" and len(args) == 1:
                return "" if args[0] is None else str(args[0])
            if node.name == "int" and len(args) == 1:
                return int(args[0])
            if node.name == "bool" and len(args) == 1:
                return bool(args[0])
            raise CelEvalError(f"Unknown CEL function {node.name!r}")

        target_val = _eval_ast(node.target, env)
        if node.name in ("all", "exists", "exists_one", "filter") and len(node.args) == 2:
            var_node, pred_node = node.args
            if not isinstance(var_node, _IdentNode):
                raise CelEvalError(f"CEL macro {node.name} expects identifier as first argument")
            items = list(target_val) if isinstance(target_val, (list, tuple, set, frozenset)) else list(target_val.keys()) if isinstance(target_val, Mapping) else []
            if len(items) > _MAX_CEL_ITERATIONS:
                raise CelEvalError(f"CEL macro {node.name} iteration limit exceeded")
            var_name = var_node.name
            if node.name == "all":
                for item in items:
                    sub_env = dict(env)
                    sub_env[var_name] = item
                    if not bool(_eval_ast(pred_node, sub_env)):
                        return False
                return True
            if node.name == "exists":
                for item in items:
                    sub_env = dict(env)
                    sub_env[var_name] = item
                    if bool(_eval_ast(pred_node, sub_env)):
                        return True
                return False
            if node.name == "exists_one":
                hits = 0
                for item in items:
                    sub_env = dict(env)
                    sub_env[var_name] = item
                    if bool(_eval_ast(pred_node, sub_env)):
                        hits += 1
                        if hits > 1:
                            return False
                return hits == 1
            if node.name == "filter":
                out: list[Any] = []
                for item in items:
                    sub_env = dict(env)
                    sub_env[var_name] = item
                    if bool(_eval_ast(pred_node, sub_env)):
                        out.append(item)
                return out

        args = [_eval_ast(a, env) for a in node.args]
        t_str = "" if target_val is None else str(target_val)
        if node.name == "startsWith" and len(args) == 1:
            return t_str.startswith(str(args[0]))
        if node.name == "endsWith" and len(args) == 1:
            return t_str.endswith(str(args[0]))
        if node.name == "contains" and len(args) == 1:
            return str(args[0]) in t_str
        if node.name == "matches" and len(args) == 1:
            return _safe_regex_search(str(args[0]), t_str)
        if node.name == "size" and len(args) == 0:
            return 0 if target_val is None else len(target_val)
        raise CelEvalError(f"Unsupported CEL method .{node.name}()")
    raise CelEvalError(f"Unknown AST node: {type(node).__name__}")


def evaluate_cel_ast(ast: Any, context: Mapping[str, Any]) -> Any:
    """Evaluate compiled CEL AST against *context*."""
    return _eval_ast(ast, context)


# ---------------------------------------------------------------------------
# Default Policy Bundle Rules (`google-cel-v1`) & `CelPolicyPort`
# ---------------------------------------------------------------------------

DEFAULT_BUNDLE_ID = "tanukura-local-baseline@2026.11"
DEFAULT_MAX_STALENESS_TTL_HOURS = 168

DEFAULT_CEL_RULES: list[dict[str, Any]] = [
    {
        "id": "taint-block-egress-allow-all",
        "pep": "ANY",
        "condition": (
            'request.taint_level == "UNTRUSTED_EXTERNAL" && '
            '(request.network_egress == "allow_all" || request.network_egress == true)'
        ),
        "effect": "DENY",
        "error_code": -32012,
        "reason_code": "BENTO_ERR_TAINT_VIOLATION",
        "reason": "UNTRUSTED_EXTERNAL taint cannot open unrestricted network egress",
    },
    {
        "id": "taint-block-secret-broker",
        "pep": "ANY",
        "condition": (
            'request.taint_level == "UNTRUSTED_EXTERNAL" && '
            '(request.pep == "PEP-3" || size(request.secrets_requested) > 0 || '
            'request.operation == "broker_secret" || request.operation == "secret.broker" || '
            'request.capability == "secret.broker")'
        ),
        "effect": "DENY",
        "error_code": -32012,
        "reason_code": "BENTO_ERR_TAINT_VIOLATION",
        "reason": "UNTRUSTED_EXTERNAL taint cannot trigger PEP-3 secret brokering",
    },
    {
        "id": "taint-block-untrusted-external-mutation-or-egress",
        "pep": "ANY",
        "condition": (
            'request.taint_level == "UNTRUSTED_EXTERNAL" && request.declassified == false && ('
            "request.is_write == true || "
            '(request.network_egress != "" && request.network_egress != "deny_all" && request.network_egress != false) || '
            'request.operation.startsWith("github.pr.") || '
            'request.operation.contains("github_pr") || '
            'request.capability.startsWith("github.pr.") || '
            'request.operation.startsWith("delete_") || '
            'request.operation.startsWith("edit_") || '
            'request.operation.startsWith("write_") || '
            'request.operation.startsWith("patch") || '
            'request.operation.startsWith("run_shell") || '
            '(request.capability.startsWith("network.egress") && !(request.capability == "network.egress.get" && request.taint_safe_readonly == true && request.is_write == false)) || '
            'request.action == "egress_http" || '
            'request.operation == "exec_isolated" || '
            'request.operation == "vm_exec_isolated" || '
            'request.operation == "map_zero_copy" || '
            '(request.operation.contains("egress") && !(request.operation == "network.egress.get" && request.taint_safe_readonly == true && request.is_write == false))'
            ")"
        ),
        "effect": "DENY",
        "error_code": -32012,
        "reason_code": "BENTO_ERR_TAINT_VIOLATION",
        "reason": "UNTRUSTED_EXTERNAL taint blocked from mutation, side-effect, or outbound egress",
    },
    {
        "id": "pep5-require-human-approval",
        "pep": "ANY",
        "condition": (
            "request.requires_human_approval == true || "
            'request.operation == "github.pr.approve" || '
            'request.operation == "github.pr.merge" || '
            'request.capability == "github.pr.approve" || '
            'request.capability == "github.pr.merge" || '
            'request.operation.startsWith("delete_")'
        ),
        "effect": "ALLOW_WITH_APPROVAL",
        "error_code": -32015,
        "reason_code": "BENTO_ERR_APPROVAL_REQUIRED",
        "reason": "High-impact mutation requires PEP-5 human approval",
    },
    {
        "id": "taint-allow-safe-readonly",
        "pep": "ANY",
        "condition": (
            'request.taint_level == "UNTRUSTED_EXTERNAL" && '
            "request.taint_safe_readonly == true && request.is_write == false && "
            "!request.requires_human_approval && size(request.secrets_requested) == 0 && "
            '(request.network_egress == "" || request.network_egress == "deny_all" || request.network_egress == false) && '
            '!request.operation.startsWith("github.pr.") && '
            '!request.operation.startsWith("delete_") && '
            '!request.operation.startsWith("exec_isolated") && '
            '!request.operation.startsWith("vm_exec_isolated") && '
            '!request.operation.startsWith("map_zero_copy") && '
            '!request.operation.startsWith("edit_") && '
            '!request.operation.startsWith("write_") && '
            '!request.operation.startsWith("patch") && '
            '!request.operation.startsWith("run_shell") && '
            '!request.capability.startsWith("github.pr.")'
        ),
        "effect": "ALLOW",
        "error_code": 0,
        "reason_code": "TAINT_SAFE_READONLY",
        "reason": "Read-only taint_safe_readonly call permitted with propagated UNTRUSTED_EXTERNAL taint",
    },
    {
        "id": "taint-deny-untrusted-external-default",
        "pep": "ANY",
        "condition": 'request.taint_level == "UNTRUSTED_EXTERNAL" && request.declassified == false',
        "effect": "DENY",
        "error_code": -32012,
        "reason_code": "BENTO_ERR_TAINT_VIOLATION",
        "reason": "UNTRUSTED_EXTERNAL taint denied by default unless taint_safe_readonly or declassified",
    },
]


class _DecisionLRUCache:
    """Thread-safe 10,000-entry, 60s TTL LRU decision cache with atomic invalidation."""

    def __init__(self, *, max_entries: int = 10_000, ttl_seconds: float = 60.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[Any, ...], tuple[float, Any]] = OrderedDict()

    def get(self, key: tuple[Any, ...]) -> Any | None:
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            ts, value = item
            if (now - ts) > self.ttl_seconds:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return value

    def put(self, key: tuple[Any, ...], value: Any) -> None:
        now = time.monotonic()
        with self._lock:
            self._entries[key] = (now, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _norm_method_fields(
    *,
    method: str | None,
    operation: str | None,
    capability: str | None,
    params: Mapping[str, Any] | None,
) -> tuple[str, str]:
    cap = str(capability or "").strip()
    op = str(operation or "").strip()
    meth = str(method or "").strip()
    if meth and "/" in meth:
        left, right = meth.split("/", 1)
        if not cap:
            cap = left.strip()
        if not op:
            op = right.strip()
    elif meth and not op:
        op = meth
    if not cap:
        cap = op or "tanukura.policy.v1"
    if not op:
        op = cap
    return cap, op


_WRITE_VERB_TOKENS: frozenset[str] = frozenset(
    {
        "append",
        "approve",
        "bash",
        "chmod",
        "chown",
        "clear",
        "cmd",
        "commit",
        "copy",
        "create",
        "delete",
        "deploy",
        "destroy",
        "diff",
        "drop",
        "edit",
        "eval",
        "exec",
        "executable",
        "execute",
        "exfil",
        "exfiltrate",
        "format",
        "grant",
        "install",
        "kill",
        "merge",
        "mkdir",
        "modify",
        "move",
        "mutate",
        "mv",
        "overwrite",
        "patch",
        "post",
        "powershell",
        "publish",
        "purge",
        "push",
        "put",
        "remove",
        "rename",
        "replace",
        "reset",
        "revoke",
        "rm",
        "rmdir",
        "rotate",
        "save",
        "send",
        "set",
        "sh",
        "shell",
        "spawn",
        "ssh",
        "symlink",
        "terminate",
        "touch",
        "truncate",
        "uninstall",
        "unlink",
        "update",
        "upload",
        "wipe",
        "write",
    }
)
_WRITE_VERB_PREFIXES: tuple[str, ...] = (
    "append",
    "approve",
    "bash",
    "chmod",
    "chown",
    "commit",
    "copy_",
    "delete",
    "deploy",
    "destroy",
    "diff_",
    "edit_",
    "eval_",
    "executable",
    "exfil",
    "format_",
    "grant",
    "mkdir",
    "move",
    "mutate",
    "mv_",
    "overwrite",
    "patch",
    "powershell",
    "purge",
    "rename",
    "replace",
    "rm_",
    "rmdir",
    "run_shell",
    "save",
    "spawn",
    "ssh_",
    "symlink",
    "terminate",
    "touch_",
    "truncate",
    "unlink",
    "wipe",
    "write",
)


def _infer_is_write(capability: str, operation: str) -> bool:
    for raw in (operation, capability):
        if not raw:
            continue
        snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw).lower()
        tokens = [tok for tok in re.split(r"[^a-z0-9]+", snake) if tok]
        if any(tok in _WRITE_VERB_TOKENS for tok in tokens):
            return True
        if any(snake.startswith(pref) or f".{pref}" in snake or f"/{pref}" in snake for pref in _WRITE_VERB_PREFIXES):
            return True
    return False


def _extract_request_fields(raw_req: Any) -> dict[str, Any]:
    if isinstance(raw_req, Mapping):
        d = dict(raw_req)
    elif hasattr(raw_req, "model_dump"):
        d = dict(raw_req.model_dump())
    else:
        d = {}
    params = d.get("params") if isinstance(d.get("params"), Mapping) else {}
    cap, op = _norm_method_fields(
        method=d.get("method"),
        operation=d.get("operation"),
        capability=d.get("capability"),
        params=params,
    )
    taint_lvl = coerce_taint_level(d.get("taint_level") or d.get("taint") or TaintLevel.TRUSTED_USER)
    net_egress = d.get("network_egress")
    if net_egress is None and "network_egress" in params:
        net_egress = params.get("network_egress")
    if net_egress is None:
        net_egress = ""

    is_write = bool(d.get("is_write") is True) or bool(params.get("is_write") is True) or _infer_is_write(cap, op)

    taint_safe_ro = bool(d.get("taint_safe_readonly", False))
    secrets_req = list(d.get("secrets_requested") or [])
    req_approval = bool(d.get("requires_human_approval") or d.get("require_human_approval") or False)
    approval_id = d.get("approval_id") or d.get("approval_request_id") or d.get("approval_token_id")
    pep = str(d.get("pep") or "PEP-2").strip().upper()
    action = str(d.get("action") or params.get("action") or "").strip()

    return {
        "cartridge_id": str(d.get("cartridge_id") or "default").strip(),
        "capability": cap,
        "operation": op,
        "method": str(d.get("method") or f"{cap}/{op}"),
        "target_resource": str(d.get("target_resource") or params.get("target") or params.get("url") or "local"),
        "taint_level": taint_lvl.value,
        "taint_rank": taint_rank(taint_lvl),
        "taint_safe_readonly": taint_safe_ro,
        "is_write": bool(is_write),
        "network_egress": net_egress,
        "secrets_requested": secrets_req,
        "requires_human_approval": req_approval,
        "approval_id": str(approval_id).strip() if approval_id else None,
        "workflow_run_id": str(d.get("workflow_run_id") or "").strip() or None,
        "pep": pep,
        "action": action,
        "declassified": bool(d.get("declassified", False)),
        "cost_estimate_usd": float(d.get("cost_estimate_usd") or 0.0),
        "tenant_id": str(d.get("tenant_id") or "default").strip(),
        "workspace_id": str(d.get("workspace_id") or "default").strip(),
        "params": dict(params),
    }


__all__ = [
    "CelCompileError",
    "CelEvalError",
    "DEFAULT_BUNDLE_ID",
    "DEFAULT_CEL_RULES",
    "DEFAULT_MAX_STALENESS_TTL_HOURS",
    "_DecisionLRUCache",
    "_extract_request_fields",
    "canonical_sha256",
    "canonicalize_jcs",
    "compile_cel",
    "evaluate_cel_ast",
    "generate_ed25519_keypair",
    "sign_jws_eddsa",
    "verify_jws_eddsa",
]


def __getattr__(name: str) -> Any:
    if name in ("CelPolicyPort", "CELPolicyPort", "PolicyPort", "PolicyEngine", "PolicyEvaluationRequest", "PolicyEvaluationResult"):
        from tanukura_bento.policy import port as _port

        return getattr(_port, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
