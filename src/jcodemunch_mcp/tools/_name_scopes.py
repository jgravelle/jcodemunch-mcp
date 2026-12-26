"""Which binding a bare Python or JavaScript name means, and where that came from.

A file can write one name for two things: an import at the top, and a parameter
of the same name further down. A plan that replaces the word edits both. Here
each occurrence gets the scope that binds it, and each binding says what it was
taken from, so a caller edits a scope only when a binding in it IS the name.

⚠⚠ A binding whose value is not understood is ``unknown``, never foreign: a
caller names it and leaves it alone.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple, Optional

from ..word_rule import word_pattern
from ._name_nodes import (
    _LONG,
    _PATTERNS,
    _field_of,
    _is_broken,
    _is_deep,
    _origin,
    _python_role,
    _python_scope,
    _text,
)


class Bind(NamedTuple):
    #: The module, or the object, it is taken from (`./core`, `require('./core')`, `ns`).
    origin: Optional[str] = None
    #: Its name there.
    original: Optional[str] = None
    #: The name is that whole module: `import * as NAME`.
    whole: bool = False
    #: Bound to a value that may be the name, by a way not read here.
    unknown: bool = False
    #: The binding spells the name of the thing taken: an import, `{ NAME } = x`.
    spells: bool = False
    #: Where that object starts, in bytes.
    at: int = -1


class Use(NamedTuple):
    #: The scope whose binding it means; that of the file when nothing binds it.
    scope: int
    #: What binds (or sets) it, when this occurrence does.
    bind: Optional[Bind] = None
    #: `{ NAME }` in an object that is built: ``key``, or ``export`` where that
    #: object is what the module hands out, or the variable the object is put in
    #: (`const api = { NAME }`), in ``into``. ``from``: ``bind`` says what
    #: `export { NAME } from x` hands on, and nothing is bound here.
    short: Optional[str] = None
    into: Optional[str] = None


class Names(NamedTuple):
    #: byte offset -> what the occurrence there means
    uses: dict[int, Use]
    #: scope -> what binds the name in it
    binds: dict[int, list[Bind]]


_JS_FUNCTIONS = frozenset({
    "function_declaration", "function_expression", "arrow_function", "method_definition",
    "generator_function_declaration", "generator_function", "class_static_block",
})
_JS_SCOPES = _JS_FUNCTIONS | {
    "statement_block", "for_statement", "for_in_statement", "catch_clause", "switch_body", "class",
    "class_declaration", "abstract_class_declaration", "interface_declaration", "type_alias_declaration",
    "function_type", "constructor_type", "function_signature", "method_signature", "call_signature",
    "construct_signature", "abstract_method_signature",
}
#: Its name is seen inside it only.
_JS_NAMED_INSIDE = frozenset({"function_expression", "generator_function", "class"})
_JS_DECLARES = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration", "function_expression",
    "generator_function", "class", "abstract_class_declaration", "interface_declaration",
    "type_alias_declaration", "enum_declaration", "function_signature", "internal_module", "module",
    "type_parameter",
})
_JS_PATTERNS = frozenset({"object_pattern", "array_pattern", "rest_pattern"})
_JS_IN_PATTERNS = _JS_PATTERNS | {"pair_pattern"}
_JS_NAMES = frozenset({
    "identifier", "type_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern",
})
_JS_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})


class Scopes:
    """The scopes of one parsed file, asked about one name at a time."""

    def __init__(self, root, text: str, language: str):
        self.root = root
        self.raw = text.encode("utf-8", "replace")
        self.python = language == "python"
        self._names: dict[str, Names] = {}
        self._above: dict[int, Any] = {}

    def names(self, word: str) -> Names:
        if word not in self._names:
            self._names[word] = self._read(word)
        return self._names[word]

    def _read(self, word: str) -> Names:
        found = []
        binds: dict[int, list[Bind]] = {}
        through: set[int] = set()  # `nonlocal NAME`: the binding is further out
        at_top: set[int] = set()  # `global NAME`
        broken: dict[int, bool] = {}
        kinds = ("identifier",) if self.python else _JS_NAMES
        for m in re.finditer(word_pattern(word).encode("utf-8"), self.raw):
            if _is_deep(self.root, m.start()):
                continue
            node = self.root.descendant_for_byte_range(m.start(), m.end())
            if node is None or node.type not in kinds or _is_broken(node, broken):
                continue
            if (node.start_byte, node.end_byte) != m.span():
                continue
            if self.python:
                role, scope = _python_role(node), _python_scope(node, self._above)
                if role == "walrus":
                    while scope.type.endswith(("_comprehension", "_expression")):
                        scope = _python_scope(scope, self._above)
                    role = "bind"
                if role in ("nonlocal", "global"):
                    (through if role == "nonlocal" else at_top).add(scope.id)
                bind = _python_bind(node, word) if role == "bind" else None
                short, declares = None, role == "bind"
            else:
                scope, bind, declares = self._js(node, word)
                short = _js_short(node)
                if short == "from":
                    bind, declares = _js_handed_on(node, word), False
            found.append((m.start(), scope, bind, short, declares))
        for _at, scope, bind, _short, declares in found:
            if declares and scope.id not in through | at_top:
                binds.setdefault(scope.id, []).append(bind)
        declared = frozenset(binds)
        uses = {}
        homes: dict[int, int] = {}
        for at, scope, bind, short, declares in found:
            home = self._home(scope, declared, at_top, homes)
            uses[at] = Use(home, bind, short, _put_in(self.root, at) if short == "key" else None)
            if bind is not None and short != "from" and not (declares and scope.id not in through | at_top):
                binds.setdefault(home, []).append(bind)  # `let NAME; NAME = ns.NAME`
        return Names(uses, binds)

    def _home(self, scope, binds: frozenset[int], at_top: set[int], homes: dict[int, int]) -> int:
        """The scope whose binding *scope* sees. ``homes`` keeps it for every scope passed."""
        path, here, found = [], scope, self.root.id
        while here.id != self.root.id:
            # A Python class body's names are seen in that body only.
            passes = bool(path) and here.type == "class_definition"
            if here.id in at_top:
                break
            if here.id in homes and not passes:
                found = homes[here.id]
                break
            if here.id in binds and not passes:
                found = here.id
                break
            if not passes:
                path.append(here.id)
            here = _python_scope(here, self._above) if self.python else self._js_scope(here)
        homes.update(dict.fromkeys(path, found))
        return found

    # ── JavaScript and TypeScript ─────────────────────────────────────────

    def _js_scope(self, node):
        """The scope around *node*. Every node passed on the way keeps the answer."""
        path, child, up = [], node, node.parent
        found = self.root
        while up is not None:
            # A declaration's own name is outside it.
            if up.type in _JS_SCOPES and not (
                up.type not in _JS_NAMED_INSIDE and child.type in _JS_NAMES and _field_of(child) == "name"
            ):
                found = up
                break
            if up.id in self._above:
                found = self._above[up.id]
                break
            path.append(up.id)
            child, up = up, up.parent
        self._above.update(dict.fromkeys(path, found))
        return found

    def _js_function(self, node):
        scope = self._js_scope(node)
        while scope.id != self.root.id and scope.type not in _JS_FUNCTIONS:
            scope = self._js_scope(scope)
        return scope

    def _js(self, node, word: str) -> tuple[Any, Optional[Bind], bool]:
        """``(scope, what it is bound to, is it declared there)``."""
        child, up = node, node.parent
        key = node.type == "shorthand_property_identifier_pattern"
        original = word if key else None
        field = None
        levels, instead = 0, None
        while up is not None:
            field = _field_of(child)
            if up.type == "pair_pattern" and field == "value":
                original = original or _text(up.child_by_field_name("key"))
            elif up.type in ("assignment_pattern", "object_assignment_pattern"):
                if field != "left":
                    return self._js_scope(node), None, False  # a default value is read
                if up.parent is not None and up.parent.type not in _JS_IN_PATTERNS:
                    instead = up.child_by_field_name("right")
            elif up.type in _JS_PATTERNS:
                levels += 1
            else:
                break
            child, up = up, up.parent
        scope = self._js_scope(node)
        if up is None:
            return scope, None, False
        kind = up.type
        if kind == "variable_declarator" and field == "name":
            if up.parent is not None and up.parent.type == "variable_declaration":
                scope = self._js_function(node)
            return scope, _value(up.child_by_field_name("value"), word, original, key, levels), True
        if kind == "assignment_expression" and field == "left":
            return scope, _value(up.child_by_field_name("right"), word, original, key, levels), False
        if kind in ("formal_parameters", "required_parameter", "optional_parameter") or (
            kind == "arrow_function" and field == "parameter"
        ):
            if field in ("value", "type"):
                return scope, None, False
            instead = instead or up.child_by_field_name("value")
            if original is not None and instead is not None and not _is_empty(instead):
                return scope, Bind(unknown=True, spells=key), True  # `({ NAME } = ns) =>`
            return scope, _then(up, word, original, key, levels), True
        if kind == "for_in_statement" and field == "left" and up.child_by_field_name("kind") is not None:
            if _text(up.child_by_field_name("kind")) == "var":
                scope = self._js_function(node)
            return scope, Bind(), True
        if (kind == "catch_clause" and field == "parameter") or (kind in _JS_DECLARES and field == "name"):
            return scope, Bind(), True
        if kind in ("import_specifier", "import_clause", "namespace_import", "import_require_clause"):
            return self.root, _js_import(up, field, word), True
        return scope, None, False


def _js_import(up, field: Optional[str], word: str) -> Bind:
    if up.type == "import_require_clause":
        return Bind((_origin(up.child_by_field_name("source")) or "").strip("'\""), None, whole=True)
    original = word
    if up.type == "import_specifier" and field == "alias":
        original = _text(up.child_by_field_name("name"))
        original = word if original == "default" else original
    statement = up
    while statement is not None and statement.type != "import_statement":
        statement = statement.parent
    source = statement.child_by_field_name("source") if statement is not None else None
    return Bind((_origin(source) or "").strip("'\""), original, whole=up.type == "namespace_import", spells=True)


def _then(up, word: str, original: Optional[str], key: bool, levels: int) -> Bind:
    """A parameter: `import("./x").then(({ NAME }) => ...)` takes it from `./x`."""
    while up is not None and up.type in ("required_parameter", "optional_parameter", "formal_parameters"):
        up = up.parent
    while up is not None and up.parent is not None and up.parent.type == "parenthesized_expression":
        up = up.parent
    call = up.parent.parent if up is not None and up.parent is not None and up.parent.type == "arguments" else None
    function = call.child_by_field_name("function") if call is not None else None
    if function is None or function.type != "member_expression":
        return Bind()
    if _text(function.child_by_field_name("property")) != "then":
        return Bind()
    origin = _origin(function.child_by_field_name("object"))
    if not (origin or "").startswith("import("):
        return Bind()
    if levels > 1:
        return Bind(unknown=True, spells=key)
    return Bind(origin, original, whole=original is None, spells=key)


def _is_empty(value) -> bool:
    """`{}` or `[]`: what most defaults are, and nothing comes out of one."""
    return value.type in ("object", "array") and value.named_child_count == 0


def _value(value, word: str, original: Optional[str], key: bool, levels: int = 0) -> Bind:
    """What `word = value`, or `{ word } = value`, binds.

    ``levels``: how many patterns hold the word. `{ inner: { word } } = value` is
    not `value.word`, and what `value.inner` is was not read.
    """
    while value is not None and value.type in ("await_expression", "parenthesized_expression", "await"):
        value = value.named_children[0] if value.named_children else None
    if value is None:
        return Bind()
    if levels > 1:
        return Bind(spells=key, unknown=not _is_empty(value))
    if original is not None:
        return Bind(
            _origin(value), original, spells=key, unknown=not _is_empty(value), at=value.start_byte,
        )
    if value.type in ("member_expression", "attribute"):
        name = _text(value.child_by_field_name("property") or value.child_by_field_name("attribute"))
        if name == word:
            of = value.child_by_field_name("object")
            return Bind(_origin(of), word, at=of.start_byte)
    text = _text(value) if value.end_byte - value.start_byte <= _LONG else ""
    if re.fullmatch(r"(?:require|import)\s*\([^()]*\)", text):
        return Bind(_origin(value), None, whole=True)
    return Bind(unknown=not text or re.search(word_pattern(word), text) is not None)


def _js_handed_on(node, word: str) -> Bind:
    parent = node.parent
    source = parent.parent.parent.child_by_field_name("source")
    if source is None:
        return Bind(unknown=True)  # `export { h as NAME }`
    taken = _text(parent.child_by_field_name("name"))
    return Bind((_origin(source) or "").strip("'\""), word if taken == "default" else taken, spells=True)


def _put_in(root, at: int) -> Optional[str]:
    """`api` for the word at *at* in `const api = { word }`."""
    node = root.descendant_for_byte_range(at, at + 1)
    holder = node.parent.parent if node is not None and node.parent is not None else None
    if holder is None or holder.type != "variable_declarator":
        return None
    return _text(holder.child_by_field_name("name"))


def _js_short(node) -> Optional[str]:
    if node.parent is not None and node.parent.type == "export_specifier":
        clause = node.parent.parent
        statement = clause.parent if clause is not None else None
        if statement is None or statement.type != "export_statement":
            return None
        taken = statement.child_by_field_name("source") is not None
        return "from" if taken or _field_of(node) == "alias" else None
    if node.type != "shorthand_property_identifier":
        return None
    up = node.parent.parent if node.parent is not None else None
    if up is None:
        return "key"
    if up.type == "export_statement":
        return "export"
    if up.type == "assignment_expression" and _origin(up.child_by_field_name("left")) in ("module.exports", "exports"):
        return "export"
    if up.type == "arguments" and up.parent is not None and up.parent.type == "call_expression":
        first = up.named_children[0] if up.named_child_count <= _TARGETS else None
        if _origin(first) in ("module.exports", "exports"):
            return "export"  # `Object.assign(exports, { NAME })`
    return "key"


# ── Python ────────────────────────────────────────────────────────────────


def _python_bind(node, word: str) -> Bind:
    child, up = node, node.parent
    path = []
    while up is not None and up.type in _PATTERNS:
        path.append(child)
        child, up = up, up.parent
    if up is None:
        return Bind()
    if up.type == "assignment":
        return _python_value(up.child_by_field_name("right"), child, path, word)
    if up.type == "augmented_assignment":
        return Bind(unknown=True)
    if up.type == "aliased_import":
        name, statement = up.child_by_field_name("name"), up.parent
    elif up.type == "dotted_name":
        name, statement = up, up.parent
    else:
        return Bind()
    if statement is not None and statement.type == "import_from_statement":
        return Bind(_origin(statement.child_by_field_name("module_name")), _text(name), spells=up.type == "dotted_name")
    if statement is not None and statement.type == "import_statement":
        return Bind(_origin(name), None, whole=True, spells=up.type == "dotted_name")
    return Bind()


#: The longest `a, b, c = ...` matched value for value: each target reads the whole list.
_TARGETS = 50


def _python_value(right, left, path: list, word: str) -> Bind:
    if right is None:
        return Bind()  # `NAME: int`
    if len(path) == 1 and right.type == "expression_list" and left.named_child_count <= _TARGETS:
        # `a, NAME = x, core.NAME`
        at = [c.id for c in left.named_children].index(path[0].id)
        values = right.named_children
        if len(values) == len(left.named_children):
            return _value(values[at], word, None, False)
    return _value(right, word, None, False)
