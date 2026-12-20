"""Generic AST symbol extractor using tree-sitter."""

import bisect
import dataclasses
import logging
import re
from dataclasses import replace
from typing import Any, Callable, Optional
from . import parse_budget
from .grammar_pack import get_parser  # #608: records a grammar failure, then re-raises

from .racket_reader import read_racket

from .astro_shared import mask_html_comments_keep_offsets, split_astro_frontmatter
from .symbols import Symbol, make_symbol_id, compute_content_hash, STATE_KINDS
from .languages import LanguageSpec, LANGUAGE_REGISTRY, template_underlying_language
from .template_shared import (
    TEMPLATE_ENGINES,
    TEMPLATE_ENGINE_LANGUAGES,
    mask_template_keep_offsets,
)
from .complexity import compute_complexity

logger = logging.getLogger(__name__)

# Languages whose constants can only be written INSIDE a type, so the constant
# walk must accept a container parent as well as no parent (#428). Membership is
# a statement about the LANGUAGE, not a preference: Java has no file-scope
# constant to find. Adding a language here without a sample in
# tests/test_constant_extraction_guard.py is the failure that issue is about.
# ⚠⚠ kotlin joined in #732, and NOT as part of the property fix -- it closes a
# hole that fix would otherwise have made structural. `const val` inside a
# `companion object` is THE idiomatic Kotlin constant, and at class or object
# scope the constant channel never ran, so it was dropped. Once
# `property_declaration` was declared, `_extract_name` began DECLINING those
# same nodes to a channel that could not accept them: disjoint, but no longer
# exhaustive. Measured before the fix: `MAX_SIZE`, `INNER_CONST` and
# `BAR_CONST` were emitted by neither channel. Found in review.
# ⚠⚠ gdscript joined in #777, and it is the cheapest entry this set has taken:
# `const_statement` was ALREADY in `GDSCRIPT_SPEC.constant_patterns` and a
# file-scope `const LIMIT = 3` already indexed, so the channel existed and the
# class body was the one scope it could not reach. The gap read as "GDScript
# constants are missing" and was really "the gate stops at file scope" -- which
# is why the fix is a name in this set rather than a second extractor.
_CLASS_SCOPED_CONSTANT_LANGUAGES = frozenset({"java", "kotlin", "php", "gdscript"})

#: Languages whose constants may be declared inside a FUNCTION body and are
#: still worth indexing. Separate from the class-scoped set above because it
#: widens a different half of the gate, and the reason does not transfer.
#:
#: ⚠⚠ Rust is here because we ALREADY index nested `fn`s. `fn outer() { fn
#: inner() {} const LIMIT: usize = 7; }` yielded `inner` and not `LIMIT`, and
#: neither is importable -- so the old behaviour was not "locals are excluded",
#: it was "locals are excluded unless they are functions". A rule that splits a
#: scope by node type is not a scope rule.
#:
#: ⚠ Deliberately NOT widened to Python or JS. A Python function's `X = 1` is a
#: runtime local rebindable on every call; a Rust `const` is a compile-time
#: binding the grammar marks as such. Same gate, different meaning, so the set
#: is named per language with a sample in tests/test_constant_extraction_guard.py.
_FUNCTION_SCOPED_CONSTANT_LANGUAGES = frozenset({"rust"})


class ByteSlicedSource:
    """A text view indexed by BYTE offsets, not character offsets.

    tree-sitter reports ``node.start_byte`` / ``node.end_byte`` as offsets into
    the UTF-8 encoding of the source. Slicing a decoded ``str`` with them is
    correct only while the file is pure ASCII: every earlier non-ASCII
    character shifts the window forward by (bytes - characters), so the
    extracted text becomes an unrelated run of source further down the file.
    The window keeps its byte width, so an ASCII identifier still comes back
    with the right LENGTH -- which is why the corruption reads as a plausible
    fragment rather than obvious garbage (#414, @MotoMato85).

    Assigning this in place of the decoded string keeps the offsets and the
    text in one coordinate system, leaving the slice expressions themselves
    untouched.

    ⚠ Not for the regex-based extractors. ``_parse_cobol_symbols`` and friends
    slice ``source`` with CHARACTER offsets from ``re`` matches and call
    ``.count()`` / ``.splitlines()`` on it; they are already correct and this
    view would break them.
    """

    __slots__ = ("_data",)

    def __init__(self, data: bytes) -> None:
        self._data = data

    def __getitem__(self, key) -> str:
        chunk = self._data[key] if isinstance(key, slice) else self._data[key:key + 1]
        try:
            return chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            # A byte-capped slice (the 120-byte signature truncations) can land
            # mid-character. Drop that trailing partial rather than emit U+FFFD.
            # ⚠ Only when the bad run reaches the END of the chunk: retrying on
            # a shorter prefix for a bad byte anywhere else would silently DROP
            # the rest of the text, which is worse than the mangling it avoids.
            # Genuinely undecodable bytes keep the old errors="replace" result.
            if exc.end == len(chunk) and exc.start >= len(chunk) - 3:
                try:
                    return chunk[:exc.start].decode("utf-8")
                except UnicodeDecodeError:
                    pass
            return chunk.decode("utf-8", errors="replace")

    def __len__(self) -> int:
        return len(self._data)

    def __str__(self) -> str:
        return self._data.decode("utf-8", errors="replace")


# Node types that represent function/call expressions per language.
# These are used to extract call_references from the AST.
_CALL_NODE_TYPES: dict[str, set[str]] = {
    "python": {"call"},
    "javascript": {"call_expression", "new_expression"},
    "typescript": {"call_expression", "new_expression"},
    "tsx": {"call_expression", "new_expression"},
    # `type_conversion_expression`: the grammar cannot tell `Generic[int](1)`
    # or `fs[i](1)` from a conversion to a generic type, and gives all three
    # this node. A conversion to a type with no name records nothing (L-171).
    "go": {"call_expression", "type_conversion_expression"},
    # `macro_invocation` and `macro_definition`: a macro's arguments and a
    # `macro_rules!` body are tokens the grammar does not parse
    # (`_record_macro_calls`, LEDGER L-164).
    "rust": {"call_expression", "macro_invocation", "macro_definition"},
    # `class_declaration`: a constructor's `super(...)` calls the constructor
    # of the class this one extends, and only the class node names that class
    # (`_record_super_constructor_calls`, LEDGER L-166).
    "java": {"method_invocation", "object_creation_expression", "class_declaration"},
    "php": {"function_call_expression", "method_call_expression", "scoped_call_expression"},
    # `method` and `singleton_method`: a method called with no receiver and no
    # arguments is a bare `identifier`, the node of a local variable, and only
    # the method around it says which it is (`_record_bare_ruby_calls`, L-172).
    "ruby": {"call", "method_call", "method", "singleton_method"},
    # `object_creation_expression`: a C# constructor is named for its class,
    # so `new Made()` is the only call of it there is (LEDGER L-170).
    "csharp": {"invocation_expression", "object_creation_expression"},
    "kotlin": {"call_expression"},
    "dart": {"function_expression_invocation"},
    "swift": {"call_expression"},
}


# Effective call-name support, not just declared call nodes. The recorder
# does not yet recognize PHP, Kotlin, Swift or Dart callees (L-158).
# Embedded hosts need their own dispatch and are unavailable to this entry.
_CALL_NAME_LANGUAGES = frozenset({
    "python", "javascript", "typescript", "tsx", "go", "rust", "java", "ruby", "csharp",
})


#: Where a call node keeps what it calls, tried in this order. `function` is
#: most grammars'; `method` is Ruby's; `name` is Java's `method_invocation`;
#: `constructor` and `type` are the two `new` forms.
_CALLEE_FIELDS = ("function", "method", "name", "constructor", "type")

#: A node that IS a name.
_CALLEE_NAME_NODES = frozenset({
    "identifier", "type_identifier", "field_identifier", "property_identifier",
    "private_property_identifier", "constant",
})

#: A node that reaches a member of something: the field that holds the MEMBER.
#: `None` means the grammar gives it no field and the member is the last named
#: child. ⚠ The member is what is called. The other side is the receiver, and
#: recording it is LEDGER L-159.
_CALLEE_MEMBER_FIELD: dict[str, Optional[str]] = {
    "member_expression": "property",         # JavaScript, TypeScript: t.m, t?.m, t.#m
    "attribute": "attribute",                # Python: t.m
    "selector_expression": "field",          # Go: t.M, pkg.F
    "field_expression": "field",             # Rust: t.m
    "scoped_identifier": "name",             # Rust: Type::assoc, a::b::f
    "member_access_expression": "name",      # C#: a.M, this.M, base.M
    "member_binding_expression": "name",     # C#: the `.M` of a?.M
    "conditional_access_expression": None,   # C#: a?.M
    "qualified_name": "name",                # C#: new Ns.Type()
    "alias_qualified_name": "name",          # C#: new global::Type()
    "qualified_type": "name",                # Go: pkg.F[T](x), t.fs[i](x)
    "scoped_type_identifier": None,          # Java: new pkg.Type()
    "annotated_type": None,                  # Java: extends @Ann Type
}

#: A node that wraps the callee: the field that holds what it wraps, `None` for
#: the first named child. A subscript resolves to its container: an element has
#: no name, and the container is what holds the function.
_CALLEE_WRAPPER_FIELD: dict[str, Optional[str]] = {
    "generic_function": "function",          # Rust: f::<T>
    "generic_name": None,                    # C#: F<T>
    "generic_type": None,                    # Java: new Type<T>(); Go: F[T](x)
    "non_null_expression": None,             # TypeScript: f!
    "parenthesized_expression": None,        # (t.m)()
    "index_expression": "operand",           # Go: fs[0], and F[T]
    "subscript": "value",                    # Python: fs[0]
    "subscript_expression": "object",        # JavaScript: fs[0]
    "element_access_expression": "expression",  # C#: fs[0]
    "postfix_unary_expression": None,        # C#: f!
    "pointer_type": None,                    # Go: *F[T](x), the call's result dereferenced
    "parenthesized_type": None,              # Go: (F[T])(x)
}

#: C#'s `a?[0]`: the last child of the conditional access is the `[0]`, which
#: has no name. The container is on the other side, in this field.
_CALLEE_ELEMENT_BINDING = "element_binding_expression"
_CALLEE_CONDITION_FIELD = "condition"

#: A Rust macro invocation or definition holds calls; it is not one, and it
#: has no callee.
_RUST_MACRO_INVOCATION = "macro_invocation"
_RUST_MACRO_DEFINITION = "macro_definition"
_RUST_MACRO_NODES = frozenset({_RUST_MACRO_INVOCATION, _RUST_MACRO_DEFINITION})
#: A Java class holds `super(...)` calls; it is not a call, and it has no callee.
_JAVA_CLASS_DECLARATION = "class_declaration"
#: A Ruby method holds bare calls; it is not a call, and it has no callee.
_RUBY_METHOD_NODES = frozenset({"method", "singleton_method"})
_CALL_NODES_OF_ANY_LANGUAGE = frozenset(
    t for types in _CALL_NODE_TYPES.values() for t in types
) - _RUST_MACRO_NODES - {_JAVA_CLASS_DECLARATION} - _RUBY_METHOD_NODES
#: A callee nests one level per `.`, `::`, `<>` or `()`; past this it has no name.
_CALLEE_MAX_DEPTH = 64

#: JavaScript and TypeScript reach a member by a string too: `t["m"]()` calls
#: what `t.m()` calls. The key is a `string`, or a `template_string` with no
#: substitution, with one part that reads as a name (LEDGER L-173 item 7).
#: ⚠ Three things keep every other grammar out, and each is needed: the node
#: is named `subscript_expression` (PHP's is too), its key is in the `index`
#: field (PHP's has no field; Go's `index_expression` and Java's
#: `array_access` have one), and the key is one of these two node types (Go's
#: string literals are neither). In those languages a string key reaches an
#: element of a container, not a member.
_JS_KEYED_MEMBER = "subscript_expression"
_JS_STRING_KEYS = frozenset({"string", "template_string"})


def _js_string_key_name(node) -> Optional[str]:
    """The member a subscript reaches when its key is a string holding a name, or None.

    A name is what could be written after a dot: letters of any script, digits
    not first, `_` and `$`. A method declared with a string that is not a name
    (`"~validate"(data) {}`) is not reached by this: LEDGER L-174.
    """
    key = node.child_by_field_name("index")
    if key is None or key.type not in _JS_STRING_KEYS or key.named_child_count != 1:
        return None
    text = key.named_children[0].text.decode("utf-8", errors="replace")
    return text if text.replace("$", "_").isidentifier() else None


def _callee_first_named(node):
    for child in node.children:
        parse_budget.checkpoint()
        if child.is_named and child.type != "comment":
            return child
    return None


def _callee_last_named(node):
    for child in reversed(node.children):
        parse_budget.checkpoint()
        if child.is_named and child.type != "comment":
            return child
    return None


def _callee_of(node):
    """The child of a call node that says what is called, or None."""
    for field in _CALLEE_FIELDS:
        parse_budget.checkpoint()
        callee = node.child_by_field_name(field)
        if callee is not None:
            return callee
    if node.child_by_field_name("receiver") is not None:
        return None  # Ruby `t.()`: a receiver and no method. The receiver is not the callee.
    for child in node.children:
        parse_budget.checkpoint()
        if child.type not in ("(", ")", "[", "]", "new"):
            return child
    return None


def _extract_call_name(node, source_bytes: bytes) -> Optional[str]:
    """The name of what a call node calls, or None when it has no name.

    - ``foo()`` -> ``foo``; ``new Foo()`` -> ``Foo``
    - a member, in every grammar's spelling (``obj.method()``, ``Type::assoc()``,
      ``a?.M()``, ``this.m()``) -> the member
    - a generic, parenthesised or chained callee -> the name underneath
    - an element of a container (``fs[0]()``) -> the container
    - a JavaScript member reached by a string that holds a name (``t["m"]()``)
      -> the member
    - a function literal called in place, or a callee of a type not named in
      the tables above -> None

    ⚠⚠ **Never fall back to "an identifier somewhere inside the callee".** That
    was the rule for every shape but JavaScript's and Python's until L-159, and
    in Go, Java, Rust, Ruby and C# the first identifier inside ``t.Recv()`` is
    the RECEIVER: the method read as never called and a function named like
    the receiver read as called. A callee this does not know records nothing.
    """
    parse_budget.checkpoint()
    current = node
    for _ in range(_CALLEE_MAX_DEPTH):
        parse_budget.checkpoint()
        if current is None:
            return None
        kind = current.type
        if kind in _CALLEE_NAME_NODES:
            return current.text.decode("utf-8", errors="replace")
        if kind in _CALL_NODES_OF_ANY_LANGUAGE:
            current = _callee_of(current)  # the call itself, or `foo()(bar)`: foo
        elif kind in _CALLEE_MEMBER_FIELD:
            field = _CALLEE_MEMBER_FIELD[kind]
            member = current.child_by_field_name(field) if field else None
            if member is None:
                member = _callee_last_named(current)
            if member is not None and member.type == _CALLEE_ELEMENT_BINDING:
                member = current.child_by_field_name(_CALLEE_CONDITION_FIELD)
            current = member
        elif kind in _CALLEE_WRAPPER_FIELD:
            if kind == _JS_KEYED_MEMBER:
                keyed = _js_string_key_name(current)
                if keyed is not None:
                    return keyed
            field = _CALLEE_WRAPPER_FIELD[kind]
            inner = current.child_by_field_name(field) if field else None
            current = inner if inner is not None else _callee_first_named(current)
        else:
            return None
    return None


#: The node a Rust macro's arguments are: tokens, not expressions.
_TOKEN_TREE = "token_tree"
#: Rust's strict and reserved keywords, which no function can be named without
#: `r#`, and the three closure traits written `Fn(u8) -> u8`. A token tree
#: hands some of these back as an `identifier` (`else`, `in`, `try`), so the
#: rule cannot rely on the token's kind. `_` is a pattern, never a name.
#: ⚠ NOT here, deliberately: `union`, `default`, `gen`, `auto`, `raw`, `safe`,
#: `macro_rules`. They are contextual, and a function may carry the name
#: (`Foo::default()`, `a.union(&b)`).
_RUST_WORDS_THAT_ARE_NOT_CALLS = frozenset({
    "abstract", "as", "async", "await", "become", "box", "break", "const", "continue", "crate", "do", "dyn",
    "else", "enum", "extern", "false", "final", "fn", "for", "if", "impl", "in", "let", "loop", "macro",
    "match", "mod", "move", "mut", "override", "priv", "pub", "ref", "return", "self", "Self", "static",
    "struct", "super", "trait", "true", "try", "type", "typeof", "unsafe", "unsized", "use", "virtual",
    "where", "while", "yield",
    "Fn", "FnMut", "FnOnce", "_",
})
#: A name after one of these is not being called: `fn name(args)` and
#: `struct Pair(u8, u8)` declare it, and `'a (dyn Tr)` and `break 'lbl (1)`
#: are a lifetime and a label.
_RUST_TOKENS_BEFORE_A_NAME_THAT_IS_NOT_CALLED = frozenset({"fn", "struct", "union", "'"})
#: One arm of a `macro_rules!`: a `token_tree_pattern`, `=>`, then the body.
_RUST_MACRO_RULE = "macro_rule"
_RUST_COMMENT_TOKENS = frozenset({"line_comment", "block_comment"})
_RUST_NAME_TOKEN_RE = re.compile(r"(?:r#)?[^\W\d]\w*\Z")


def _token_text(node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _rust_name_token(node) -> Optional[str]:
    """The name a token could be calling by, or None.

    An ``identifier``, or a contextual keyword the grammar gives its own token
    kind (``default``, ``union``, ``gen``): such a token's kind IS its text.
    """
    if node.type == "identifier":
        name = _token_text(node)
    elif not node.is_named and _RUST_NAME_TOKEN_RE.match(node.type):
        name = node.type
    else:
        return None
    return None if name in _RUST_WORDS_THAT_ARE_NOT_CALLS else name


def _macro_token_trees(macro) -> list:
    """The token trees a macro node holds calls in.

    An invocation: its arguments. A ``macro_rules!`` definition: the BODY of
    each arm, never its pattern (a ``token_tree_pattern``, a different node),
    so ``($f:ident ( $x:expr ))`` declares nothing as called.
    """
    if macro.type == _RUST_MACRO_INVOCATION:
        return [child for child in macro.children if child.type == _TOKEN_TREE]
    trees = []
    for rule in macro.children:
        parse_budget.checkpoint()
        if rule.type == _RUST_MACRO_RULE:
            trees.extend(child for child in rule.children if child.type == _TOKEN_TREE)
    return trees


def _record_macro_calls(macro, calls: list[tuple[int, str]]) -> None:
    """Record the calls written in one Rust macro invocation or definition.

    A macro's arguments are not parsed: ``assert_eq!(e(x), seq([y]))`` holds a
    ``token_tree`` of tokens, and no ``call_expression``. A function called only
    inside ``assert_eq!``, ``vec!`` or a test macro had no caller, and Rust tests
    are written almost entirely inside such macros (LEDGER L-164). The body of
    a ``macro_rules!`` arm is the same: a test that defines a local macro and
    calls its helper only there (ripgrep's ``sgramq``) had no caller either.

    The rule: a name directly followed by a parenthesised group is a call of
    that name. ``f(x)``, ``t.m(x)`` and ``a::b::f(x)`` all end in that shape; a
    turbofish between the two (``f::<T>(x)``) is stepped over. Not a call: a
    reserved word (``in (0..n)``), a name being declared (``fn name(x)``), a
    lifetime or label, a name followed by ``!`` (the next macro's own name),
    and an attribute written in the macro's body (``#[cfg(not(test))]``).

    ⚠⚠ **Every token is read ONCE, from the invocation down, and it must stay
    so.** Two earlier versions did not (L-164's review, twice). The first
    walked BACK from each group to find a turbofish's ``<``: N * N on a macro
    of N comparisons. The second made every nested tree a call node and asked
    each for its ancestors: depth times trees, and a file nested 160 deep ran
    past the parse budget and was skipped whole. Hence the invocation is the
    node the walk hands over, its trees are walked here with a stack, and
    nothing asks a node for its parent.
    ``tests/test_parse_path_loops_are_linear.py`` doubles width and depth.
    ⚠ A parsed attribute (``#[cfg(any(unix, not(windows)))]`` on an item or a
    statement) is not under a macro invocation, so it is never reached.
    ⚠ Tokens cannot tell a call from a tuple-struct pattern or an enum variant
    with a field: ``Some(y)`` and ``A(u8)`` are recorded. Toward not reporting.
    """
    found: list[tuple[int, str]] = []
    trees = _macro_token_trees(macro)
    while trees:
        parse_budget.checkpoint()
        children = trees.pop().children
        count = len(children)
        pending = None  # (start, name) a group directly after would be a call of
        i = 0
        while i < count:
            parse_budget.checkpoint()
            token = children[i]
            kind = token.type
            if kind in _RUST_COMMENT_TOKENS:
                i += 1  # `name /* why */ (args)` is still a call of `name`
                continue
            if kind == _TOKEN_TREE:
                opener = token.children[0].type if token.children else ""
                is_attribute = opener == "[" and i >= 1 and (
                    children[i - 1].type == "#"
                    or (children[i - 1].type == "!" and i >= 2 and children[i - 2].type == "#")
                )
                if not is_attribute:
                    if pending is not None and opener == "(":
                        found.append(pending)
                    trees.append(token)
                pending = None
            elif kind == "::" and pending is not None and i + 1 < count and children[i + 1].type in ("<", "<<"):
                # A turbofish: step over `::<...>` and keep the name before it.
                depth = 0
                i += 1
                while i < count:
                    parse_budget.checkpoint()
                    inner = children[i].type
                    if inner == "<":
                        depth += 1
                    elif inner == "<<":
                        depth += 2
                    elif inner == ">":
                        depth -= 1
                    elif inner == ">>":
                        depth -= 2
                    if depth <= 0:
                        break
                    i += 1
            else:
                name = _rust_name_token(token)
                if name is not None and not (
                    i >= 1 and children[i - 1].type in _RUST_TOKENS_BEFORE_A_NAME_THAT_IS_NOT_CALLED
                ):
                    pending = (token.start_byte, name)
                else:
                    pending = None
            i += 1
    found.sort()  # the stack reads inner trees out of source order
    calls.extend(found)


def _java_first_named(node):
    """The first named child that is not a comment. Java's are `line_comment` and `block_comment`."""
    for child in node.children:
        parse_budget.checkpoint()
        if child.is_named and not child.type.endswith("comment"):
            return child
    return None


def _record_super_constructor_calls(node, source_bytes: bytes, calls: list[tuple[int, str]]) -> None:
    """Append a Java class's `super(...)` calls to ``calls``, under the superclass's name.

    A Java constructor is named for its class, so ``new Base()`` records
    ``Base``. A subclass reaches the same constructor with ``super(...)``, an
    ``explicit_constructor_invocation`` that names nothing: the name is on the
    class, in ``extends Base``. Without it the constructor of a class that is
    only ever subclassed had no caller on record (LEDGER L-166).

    Read from the class node DOWN: its direct constructors, and the first
    statement of each. ⚠ Since JDK 25 statements may come before the call
    (``Kid(int x) { check(x); super(x); }``); the grammar here parses that
    ``super`` as an error node, so it records nothing (L-169).
    ⚠ Never from the call node up. Asking a node for its parent costs the depth
    of the tree, once per call (L-164).
    ⚠ ``this(...)`` is left out. It calls a constructor of the enclosing one's
    own name, and a call of the enclosing function's name is dropped as
    recursion wherever calls are attributed.
    A class that extends nothing calls ``Object``'s constructor: nothing to record.
    """
    superclass = node.child_by_field_name("superclass")
    body = node.child_by_field_name("body")
    if superclass is None or body is None:
        return
    name = _extract_call_name(_java_first_named(superclass), source_bytes)
    if not name:
        return
    for member in body.children:
        parse_budget.checkpoint()
        if member.type != "constructor_declaration":
            continue
        constructor_body = member.child_by_field_name("body")
        first = _java_first_named(constructor_body) if constructor_body is not None else None
        if first is None or first.type != "explicit_constructor_invocation":
            continue
        called = first.child_by_field_name("constructor")
        if called is not None and called.type == "super":
            calls.append((first.start_byte, name))


#: Ruby nodes whose `identifier` children are names being INTRODUCED: a
#: parameter list, the targets of a multiple assignment, `rescue => e`.
_RUBY_NODES_THAT_DECLARE_THEIR_NAMES = frozenset({
    "method_parameters", "block_parameters", "lambda_parameters", "destructured_parameter",
    "left_assignment_list", "destructured_left_assignment", "rest_assignment", "exception_variable",
})
#: Ruby parameters with a default: the `name` is introduced, the `value` is read.
_RUBY_NODES_THAT_DECLARE_THEIR_NAME_FIELD = frozenset({
    "optional_parameter", "keyword_parameter", "splat_parameter", "hash_splat_parameter", "block_parameter",
})
_RUBY_ASSIGNMENTS = frozenset({"assignment", "operator_assignment"})
#: Ruby nodes with a `pattern` field whose names are all captures:
#: `case x in [a, b]`, `x in [a, b]`, `x => {name:}`.
_RUBY_NODES_WITH_A_PATTERN = frozenset({"in_clause", "test_pattern", "match_pattern"})
#: A scope of its own inside a method. A nested method is read when the walk
#: reaches it; a class body is in no method.
_RUBY_NODES_WITH_THEIR_OWN_SCOPE = _RUBY_METHOD_NODES | {"class", "module", "singleton_class"}
#: A block's implicit parameters: `it` (Ruby 3.4) and `_1` to `_9`. No node declares them.
_RUBY_IMPLICIT_BLOCK_PARAMETERS = frozenset({"it"} | {f"_{n}" for n in range(1, 10)})


def _record_bare_ruby_calls(node, calls: list[tuple[int, str]]) -> None:
    """Append the bare-name calls of one Ruby method to ``calls``.

    Ruby writes a call of a method with no receiver and no arguments as a bare
    name (``settings``), and the grammar gives it the ``identifier`` node of a
    local variable. Read as no call, the commonest way one Ruby method calls
    another recorded nothing, and a helper called only so had no caller on
    record (LEDGER L-172).

    The rule is Ruby's own: a bare name is a local variable once the method
    has introduced it (a parameter, an assignment, a block parameter, a
    pattern capture, ``rescue => e``), and a method call otherwise. Names are
    met in source order, so ``y = x; x = 2`` reads the first ``x`` as a call.

    Read from the method node DOWN, once. ⚠ Never from an identifier up:
    asking a node for its parent costs the depth of the tree (L-164).
    ⚠ A block parameter stays a local to the end of the method, where Ruby
    ends it with its block. Toward reporting, and rare.
    ⚠ What the grammar could not parse (an ``ERROR`` node) is read as
    introducing every name in it: a name the walk cannot place is not called.
    ⚠ The method and the receiver of a ``call`` node are left to
    ``_record_call``, which records both.
    ⚠ These calls are appended when the method node is met, so they come
    before the method's ``call`` nodes in its references.
    """
    declared: set[str] = set()
    found: list[tuple[int, str]] = []
    # (node, its parent's type, its field in the parent, inside a pattern)
    stack: list[tuple[Any, str, Optional[str], bool]] = []
    for i in range(node.child_count - 1, -1, -1):
        parse_budget.checkpoint()
        stack.append((node.children[i], node.type, node.field_name_for_child(i), False))
    while stack:
        parse_budget.checkpoint()
        current, parent, field, in_pattern = stack.pop()
        kind = current.type
        if kind in _RUBY_NODES_WITH_THEIR_OWN_SCOPE:
            continue
        if kind == "identifier":
            name = current.text.decode("utf-8", errors="replace")
            if (
                in_pattern
                or parent in _RUBY_NODES_THAT_DECLARE_THEIR_NAMES
                or (parent in _RUBY_NODES_THAT_DECLARE_THEIR_NAME_FIELD and field != "value")
                or (parent in _RUBY_ASSIGNMENTS and field == "left")
                or (parent == "for" and field == "pattern")
            ):
                declared.add(name)
            elif (parent == "call" and field in ("method", "receiver")) or (
                # `def obj.m`: `obj` is a local of the scope AROUND the method
                parent in _RUBY_METHOD_NODES and field in ("name", "object")
            ) or parent in ("setter", "alias", "undef"):
                pass  # `def name=(v)`: the `setter` node holds the method's own name
            elif name not in declared and name not in _RUBY_IMPLICIT_BLOCK_PARAMETERS:
                found.append((current.start_byte, name))
            continue
        if in_pattern and kind == "keyword_pattern" and current.child_by_field_name("value") is None:
            key = current.child_by_field_name("key")  # `in {name:}` captures `name`
            if key is not None:
                declared.add(key.text.decode("utf-8", errors="replace"))
        holds_a_pattern = kind in _RUBY_NODES_WITH_A_PATTERN
        unparsed = kind == "ERROR"
        children = current.children
        for i in range(len(children) - 1, -1, -1):
            parse_budget.checkpoint()
            child_field = current.field_name_for_child(i)
            stack.append((children[i], kind, child_field, in_pattern or unparsed or (holds_a_pattern and child_field == "pattern")))
    calls.extend(found)


def _record_call(node, source_bytes: bytes, calls: list[tuple[int, str]]) -> None:
    """Append what one call node calls to ``calls``. THE one recorder.

    ⚠ Ruby alone records a second name. Its grammar gives a method called with
    no receiver and no arguments (``settings``) the same ``identifier`` node as
    a local variable, so in ``settings.environment`` the receiver may itself be
    a call. It is recorded too: leaving it out reported 27 of sinatra's methods
    as uncalled that the old rule had found (LEDGER L-159).
    ⚠ The rule is keyed on the FIELD, not on the language. Of the grammars in
    ``_CALL_NODE_TYPES`` only Ruby has a ``receiver`` field on a call node. Go
    and Kotlin have one too, on a method DECLARATION, which is never a call
    node. Before a grammar's call nodes are added (L-158), check that none of
    them carries the field.
    """
    if node.type in _RUST_MACRO_NODES:
        _record_macro_calls(node, calls)
        return
    if node.type == _JAVA_CLASS_DECLARATION:
        _record_super_constructor_calls(node, source_bytes, calls)
        return
    if node.type in _RUBY_METHOD_NODES:
        _record_bare_ruby_calls(node, calls)
        return
    name = _extract_call_name(node, source_bytes)
    if name:
        calls.append((node.start_byte, name))
    receiver = node.child_by_field_name("receiver")
    if receiver is not None and receiver.type == "identifier":
        calls.append((receiver.start_byte, receiver.text.decode("utf-8", errors="replace")))


def _collect_calls(
    node,
    call_types: set[str],
    source_bytes: bytes,
    results: list[tuple[int, str]],
) -> None:
    """Iteratively walk AST collecting call nodes using explicit stack.

    Uses an explicit stack to avoid Python's recursion limit on deeply
    nested or generated code.

    Args:
        node: Current AST node (used as the initial stack entry)
        call_types: Set of node type names that represent calls
        source_bytes: Source bytes for decoding text
        results: Out list of (byte_offset, called_name) tuples
    """
    stack = [node]
    while stack:
        parse_budget.checkpoint()
        current = stack.pop()
        if current.type in call_types:
            _record_call(current, source_bytes, results)
        # Extend with all children at once (push in reverse for pre-order)
        stack.extend(reversed(current.children))


class CallCollectionUnavailable(Exception):
    """Whole-file call names could not be collected; this is not an empty set."""


def collect_file_call_names(content: str, language: str, repo: Optional[str] = None) -> set[str]:
    """Collect syntactic calls and Python callable-use names across a file.

    Reuse the existing recorder and per-file parse budget. Unsupported or
    disabled languages, unavailable grammars and budget failures raise
    ``CallCollectionUnavailable``; a file with no recorded uses returns set().
    ``repo`` selects the same project language configuration as ``parse_file``.
    Python also includes decorators and references passed directly as call
    arguments. These indicate callable use, not proven runtime invocation.
    """
    if language not in _CALL_NAME_LANGUAGES:
        raise CallCollectionUnavailable(f"Call collection is unavailable for {language or 'unknown language'}")
    try:
        source_bytes = content.encode("utf-8")
    except UnicodeError as exc:
        raise CallCollectionUnavailable(f"Source cannot be encoded: {exc}") from exc

    try:
        with parse_budget.armed(language, len(source_bytes)) as scope:
            from ..config import is_language_enabled

            if not is_language_enabled(language, repo=repo):
                raise CallCollectionUnavailable(f"Language {language} is disabled")
            try:
                parser = get_parser(language)
                tree = parser.parse(source_bytes)
            except parse_budget.ParseBudgetExceeded:
                raise
            except Exception as exc:
                logger.debug("Call collection grammar failed for %s", language, exc_info=True)
                raise CallCollectionUnavailable(f"Grammar failed for {language}: {exc}") from exc
            if tree is None:
                raise CallCollectionUnavailable(f"Grammar produced no tree for {language}")
            calls: list[tuple[int, str]] = []
            _collect_calls(tree.root_node, _CALL_NODE_TYPES[language], source_bytes, calls)
            if language == "python":
                # Query-time references only; do not widen stored call_references.
                stack = [tree.root_node]
                while stack:
                    parse_budget.checkpoint()
                    current = stack.pop()
                    if current.type in {"decorator", "argument_list"}:
                        for reference in current.named_children:
                            parse_budget.checkpoint()
                            if reference.type == "keyword_argument":
                                reference = reference.child_by_field_name("value")
                            if reference is not None:
                                name = _extract_call_name(reference, source_bytes)
                                if name:
                                    calls.append((reference.start_byte, name))
                    stack.extend(reversed(current.children))
            names = {name for _, name in calls}
            if scope is not None and not scope.cancelled and scope.remaining() <= 0:
                scope.stop()
        if scope is not None and scope.cancelled:
            raise scope.error()
    except parse_budget.ParseBudgetExceeded as exc:
        limit = f" of {scope.budget:g}s" if scope is not None else ""
        raise CallCollectionUnavailable(
            f"Call collection exceeded its parse budget{limit}. "
            "Raise JCODEMUNCH_PARSE_BUDGET_SECONDS to allow more time."
        ) from exc
    return names


def _line_numbers(text: str) -> Callable[[int], int]:
    """Return the function that gives the 1-based line of an offset in ``text``.

    ⚠ One table per file (L-117). A parser that numbers its symbols with
    ``text.count("\n", 0, offset)`` reads the file from the start for each one;
    ``tests/test_parse_path_loops_are_linear.py`` fails on that spelling
    anywhere in this package.
    """
    newline_offsets = [m.start() for m in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        return bisect.bisect_left(newline_offsets, offset) + 1

    return line_of


def _attribute_calls_to_symbols(
    symbols: list[Symbol],
    calls: list[tuple[int, str]],
) -> None:
    """Attribute pre-collected call sites to their enclosing symbols.

    This is the cheap second step after call sites have been collected
    (either during ``_walk_tree`` or via ``_collect_calls``). A call belongs
    to the innermost callable holding its offset: of those that hold it, the
    one that starts last.

    ⚠ One sweep over the calls in offset order, with the callables that have
    started kept on a stack (L-117). The lookup this replaces rebuilt the list
    of starts for every call and then walked back over every callable that did
    not hold it, so a file of N functions followed by N module-level calls
    cost N * N. A callable is pushed once and popped once here; one that ended
    before a call cannot hold a later call, so popping it loses nothing.
    """
    if not calls:
        return

    callable_syms = [
        (s.byte_offset, s.byte_offset + s.byte_length, s.line, s)
        for s in symbols
        if s.kind in ("function", "method") and s.byte_offset >= 0
    ]
    callable_syms.sort(key=lambda x: x[0])

    if not callable_syms:
        return

    enclosing_of: list[Optional[Symbol]] = [None] * len(calls)
    started: list[tuple[int, Symbol]] = []  # (end, symbol), in start order
    next_sym = 0
    for call_idx in sorted(range(len(calls)), key=lambda i: calls[i][0]):
        parse_budget.checkpoint()
        call_offset = calls[call_idx][0]
        while next_sym < len(callable_syms) and callable_syms[next_sym][0] <= call_offset:
            parse_budget.checkpoint()
            started.append((callable_syms[next_sym][1], callable_syms[next_sym][3]))
            next_sym += 1
        while started and started[-1][0] < call_offset:
            parse_budget.checkpoint()
            started.pop()
        if started:
            enclosing_of[call_idx] = started[-1][1]

    # References are appended in the order the calls were collected, and a
    # name already in a symbol's list is looked up in a set, not in the list.
    recorded: dict[int, set[str]] = {}
    for (_call_offset, called_name), enclosing in zip(calls, enclosing_of):
        parse_budget.checkpoint()
        if enclosing is None or enclosing.name == called_name:
            continue
        names = recorded.get(id(enclosing))
        if names is None:
            names = recorded[id(enclosing)] = set(enclosing.call_references)
        if called_name not in names:
            names.add(called_name)
            enclosing.call_references.append(called_name)


def _extract_call_references(
    root_node,
    symbols: list[Symbol],
    source_bytes: bytes,
    language: str,
) -> None:
    """Extract call references via a standalone AST walk (for custom parsers).

    Used by custom parsers (C++, Elixir, etc.) that don't go through
    ``_parse_with_spec`` / ``_walk_tree``.  The generic path uses
    ``_walk_tree(call_types=..., calls=...)`` instead to avoid a second walk.
    """
    call_types = _CALL_NODE_TYPES.get(language)
    if not call_types:
        return

    calls: list[tuple[int, str]] = []
    _collect_calls(root_node, call_types, source_bytes, calls)
    _attribute_calls_to_symbols(symbols, calls)


#: Languages in which a bare `_` is the language's own DISCARD: it cannot be
#: read back, several may sit in one scope, and it declares no name. Go's blank
#: identifier, Rust's unnamed `const _` (the static-assertion idiom), Swift's,
#: Scala's and OCaml's wildcard pattern (`let _ = main ()`), Nim's `let _`, and
#: Julia, where an all-underscore identifier is write-only.
#:
#: ⚠ EVERY KIND is dropped, not only constants: Go's `func _() {}` is the
#: compile-time-assertion idiom and `type _ int` is legal, and neither can be
#: referenced any more than `const _` can. A backticked Scala `` `_` `` is a
#: real name, keeps its backticks in the symbol name, and is untouched.
#:
#: ⚠⚠ An ALLOWLIST, and it must stay one. In JavaScript, TypeScript and Python
#: `_` is an ordinary identifier (lodash is conventionally bound to it), so a
#: rule keyed on the spelling would delete real symbols. Add a language only
#: when its reference says `_` cannot be read back. Only the BARE underscore:
#: `_x` is a name everywhere, and `__` is a name everywhere EXCEPT Julia, whose
#: rule is "all-underscore identifiers are write-only" -- so there `__` and
#: `___` are the discard too (`_is_discard_name`).
_BLANK_IDENTIFIER_LANGUAGES: frozenset[str] = frozenset(
    {"go", "julia", "nim", "ocaml", "rust", "scala", "swift"}
)


def _is_discard_name(name: str, language: str) -> bool:
    """Is `name` the discard of a language in `_BLANK_IDENTIFIER_LANGUAGES`?

    The bare `_` for all of them. Julia's property is wider than that spelling:
    ANY all-underscore identifier is write-only there, so keying Julia on `_`
    alone would be a guard against one spelling of its own rule.
    """
    if name == "_":
        return True
    return language == "julia" and bool(name) and set(name) == {"_"}


def parse_file(content: str, filename: str, language: str, source_bytes: Optional[bytes] = None, repo: Optional[str] = None) -> list[Symbol]:
    """Parse source code and extract symbols using tree-sitter.

    Args:
        content: Raw source code
        filename: File path (for ID generation)
        language: Language name (must be in LANGUAGE_REGISTRY)
        source_bytes: Optional pre-encoded UTF-8 bytes. If provided, avoids
            a redundant encode() call when the caller has already encoded content.
        repo: Optional folder path used to consult per-project .jcodemunch.jsonc
            when checking whether the language is enabled.

    Returns:
        List of Symbol objects

    Raises:
        ParseBudgetExceeded: this file ran past
            ``JCODEMUNCH_PARSE_BUDGET_SECONDS`` and was stopped, in a
            tree-sitter parse (L-114) or at a Python-side checkpoint (L-116). Raised
            here, after the dispatch, because most dedicated parsers catch
            ``Exception`` around their parse and return ``[]``.
    """
    if language not in LANGUAGE_REGISTRY:
        return []  # before the encode: an unregistered language never raised on its text
    if source_bytes is None:
        source_bytes = content.encode("utf-8")
    with parse_budget.armed(language, len(source_bytes)) as scope:
        symbols = _parse_file_within_budget(content, filename, language, source_bytes, repo)
        # The clock is read once in `CHECK_EVERY` checkpoints, and one slow call
        # (a regex over the whole file) passes none: a file can finish past its
        # deadline with no checkpoint having seen it. It is over budget all the
        # same, so it is skipped and named like any other (L-116, review round 3).
        if scope is not None and not scope.cancelled and scope.remaining() <= 0:
            scope.stop()
    if scope is not None and scope.cancelled:
        raise scope.error()
    return symbols


def _parse_file_within_budget(content: str, filename: str, language: str, source_bytes: Optional[bytes], repo: Optional[str]) -> list[Symbol]:
    """`parse_file`'s dispatch; every parser it loads carries the open deadline."""
    parse_budget.checkpoint()
    if language not in LANGUAGE_REGISTRY:
        return []

    # Skip parsing if the language is not in the configured languages list.
    # When languages config is None (default), all languages are enabled.
    # Pass repo so that per-project .jcodemunch.jsonc overrides the global config.
    try:
        from ..config import is_language_enabled as _is_lang_enabled
        if not _is_lang_enabled(language, repo=repo):
            return []
    except ImportError:
        pass  # config module not available (e.g. standalone use)

    if source_bytes is None:
        source_bytes = content.encode("utf-8")

    # Track the tree for call reference extraction (custom parsers may return it)
    root_node: Any = None
    python_parameter_counts: Optional[dict[int, int]] = {} if language == "python" else None

    if language == "cpp":
        symbols, root_node = _parse_cpp_symbols(source_bytes, filename)
    elif language == "elixir":
        symbols = _parse_elixir_symbols(source_bytes, filename)
    elif language == "blade":
        symbols = _parse_blade_symbols(source_bytes, filename)
    elif language == "razor":
        symbols = _parse_razor_symbols(source_bytes, filename)
    elif language == "aspx":
        symbols = _parse_aspx_symbols(source_bytes, filename)
    elif language == "erb":
        symbols = _parse_erb_symbols(source_bytes, filename)
    elif language == "astro":
        symbols = _parse_astro_symbols(source_bytes, filename)
    elif language in TEMPLATE_ENGINE_LANGUAGES:
        symbols = _parse_template_symbols(source_bytes, filename, language, repo=repo)
    elif language == "nix":
        symbols = _parse_nix_symbols(source_bytes, filename)
    elif language == "vue":
        symbols = _parse_vue_symbols(source_bytes, filename)
    elif language == "svelte":
        symbols = _parse_svelte_symbols(source_bytes, filename)
    elif language == "ejs":
        symbols = _parse_ejs_symbols(source_bytes, filename)
    elif language == "verse":
        symbols = _parse_verse_symbols(source_bytes, filename)
    elif language == "lua":
        symbols = _parse_lua_symbols(source_bytes, filename)
    elif language == "luau":
        symbols = _parse_luau_symbols(source_bytes, filename)
    elif language == "erlang":
        symbols = _parse_erlang_symbols(source_bytes, filename)
    elif language == "fortran":
        symbols = _parse_fortran_symbols(source_bytes, filename)
    elif language == "haskell":
        symbols = _parse_haskell_symbols(source_bytes, filename)
    elif language == "sql":
        symbols = _parse_sql_symbols(source_bytes, filename)
    elif language == "objc":
        symbols = _parse_objc_symbols(source_bytes, filename)
    elif language == "proto":
        symbols = _parse_proto_symbols(source_bytes, filename)
    elif language == "hcl":
        symbols = _parse_hcl_symbols(source_bytes, filename)
    elif language == "graphql":
        symbols = _parse_graphql_symbols(source_bytes, filename)
    elif language == "julia":
        symbols = _parse_julia_symbols(source_bytes, filename)
    elif language == "groovy":
        symbols = _parse_groovy_symbols(source_bytes, filename)
    elif language == "autohotkey":
        symbols = _parse_autohotkey_symbols(source_bytes, filename)
    elif language == "asm":
        symbols = _parse_asm_symbols(source_bytes, filename)
    elif language == "vhdl":
        symbols = _parse_vhdl_symbols(source_bytes, filename)
    elif language == "verilog":
        symbols = _parse_verilog_symbols(source_bytes, filename)
    elif language == "xml":
        symbols = _parse_xml_symbols(source_bytes, filename)
    elif language == "yaml":
        symbols = _parse_yaml_symbols(source_bytes, filename)
    elif language == "ansible":
        symbols = _parse_ansible_symbols(source_bytes, filename)
    elif language == "openapi":
        symbols = _parse_openapi_symbols(source_bytes, filename)
    elif language == "al":
        symbols = _parse_al_symbols(source_bytes, filename)
    elif language == "css":
        symbols = _parse_css_symbols(source_bytes, filename)
    elif language == "scss":
        symbols = _parse_scss_symbols(source_bytes, filename)
    elif language == "toml":
        symbols = _parse_toml_symbols(source_bytes, filename)
    elif language == "pascal":
        symbols = _parse_pascal_symbols(source_bytes, filename)
    elif language == "matlab":
        symbols = _parse_matlab_symbols(source_bytes, filename)
    elif language == "ada":
        symbols = _parse_ada_symbols(source_bytes, filename)
    elif language == "cobol":
        symbols = _parse_cobol_symbols(source_bytes, filename)
    elif language == "commonlisp":
        symbols = _parse_commonlisp_symbols(source_bytes, filename)
    elif language == "solidity":
        symbols = _parse_solidity_symbols(source_bytes, filename)
    elif language == "zig":
        symbols = _parse_zig_symbols(source_bytes, filename)
    elif language == "powershell":
        symbols = _parse_powershell_symbols(source_bytes, filename)
    elif language == "apex":
        symbols = _parse_apex_symbols(source_bytes, filename)
    elif language == "ocaml":
        symbols = _parse_ocaml_symbols(source_bytes, filename)
    elif language == "fsharp":
        symbols = _parse_fsharp_symbols(source_bytes, filename)
    elif language == "clojure":
        symbols = _parse_clojure_symbols(source_bytes, filename)
    elif language == "elisp":
        symbols = _parse_elisp_symbols(source_bytes, filename)
    elif language == "nim":
        symbols = _parse_nim_symbols(source_bytes, filename)
    elif language == "tcl":
        symbols = _parse_tcl_symbols(source_bytes, filename)
    elif language == "dlang":
        symbols = _parse_dlang_symbols(source_bytes, filename)
    elif language == "racket":
        symbols = _parse_racket_symbols(source_bytes, filename, repo=repo)
    elif language in ("sass", "less", "styl"):
        symbols = []  # No tree-sitter grammar; files indexed for text search only
    elif language == "json":
        symbols = _parse_json_symbols(source_bytes, filename)
    else:
        spec = LANGUAGE_REGISTRY[language]
        symbols = _parse_with_spec(
            source_bytes, filename, language, spec, python_parameter_counts
        )
        # _parse_with_spec calls _extract_call_references internally
        root_node = None  # already handled inside _parse_with_spec

    # Extract call references for custom parsers that created a tree
    if root_node is not None:
        _extract_call_references(root_node, symbols, source_bytes, language)

    # A language's DISCARD binds nothing, so it names nothing (#763). Dropped
    # here, once, rather than in each extraction channel: Go's `var` channel
    # had its own skip and its `const` channel did not, which is how the report
    # arrived. BEFORE disambiguation, or two `_` leave `~1`/`~2` ordinals behind.
    if language in _BLANK_IDENTIFIER_LANGUAGES:
        symbols = [s for s in symbols if not _is_discard_name(s.name, language)]

    if language in _JS_BINDING_LANGUAGES:
        symbols = _settle_assigned_members(symbols)

    # Disambiguate overloaded symbols + compute complexity in a single pass
    symbols = _disambiguate_and_compute_complexity(
        symbols, source_bytes, python_parameter_counts
    )

    return symbols


def _parse_with_spec(
    source_bytes: bytes,
    filename: str,
    language: str,
    spec: LanguageSpec,
    python_parameter_counts: Optional[dict[int, int]] = None,
) -> list[Symbol]:
    """Parse source bytes using one language spec."""
    try:
        parser = get_parser(spec.ts_language)
        if spec.ts_language in _C_FAMILY_TYPEDEF_LANGUAGES:
            tree = _parse_c_family(parser, source_bytes)
        else:
            tree = parser.parse(source_bytes)
    except Exception:
        # A grammar that could not be loaded was recorded by grammar_pack.get_parser.
        return []

    symbols: list[Symbol] = []

    # Collect call sites during the same walk as symbol extraction (single pass).
    ct = _CALL_NODE_TYPES.get(language)
    calls: list[tuple[int, str]] = [] if ct else []
    _walk_tree(tree.root_node, spec, source_bytes, filename, language, symbols, None,
               call_types=ct, calls=calls if ct else None,
               python_parameter_counts=python_parameter_counts)

    # Attribute collected call sites to enclosing symbols (cheap — no AST walk)
    if calls:
        _attribute_calls_to_symbols(symbols, calls)

    # ⚠ AFTER call attribution, deliberately. A struct field's span sits inside
    # its type's, so adding the fields first would let them claim calls the
    # type should have carried.
    if language == "go":
        _attach_go_receivers_and_fields(
            tree.root_node, symbols, source_bytes, filename
        )

    return symbols


#: How many macro tokens one class head may carry before it is left as parsed.
_EXPORT_MACRO_PASSES = 4
_C_FAMILY_RECORD_SPECIFIERS = frozenset({"class_specifier", "struct_specifier", "union_specifier"})
#: The C grammar reads `enum API E { A, B };` as the same function shape (L-47).
_C_FAMILY_MACRO_HEADS = _C_FAMILY_RECORD_SPECIFIERS | {"enum_specifier"}


#: The declarator a macro enum's misparse can give: its name, or a qualified
#: underlying type that took the name's slot. Never an array (L-47 review).
_ENUM_MACRO_TARGETS = frozenset({"identifier", "field_identifier", "qualified_identifier"})


def _enum_macro(node):
    """The macro in `enum class API E { A, B };`, read as a variable (L-47).

    The C++ grammar reads `enum class API` as an elaborated type, `E` as a
    variable and the enumerator list as a brace initializer, in a
    `declaration` (or a `field_declaration` in a class body). ⚠ A plain
    `enum Color c { RED };` is the SAME tree and a real, brace-initialised
    variable, so a plain enum is taken only when its list holds two or more
    entries, which no enum-typed scalar accepts. A scoped head (`enum class`,
    `enum struct`) with a list is never a variable: that elaborated form is
    legal only in an opaque declaration, which has no list.
    ⚠ Entries are counted WITHOUT comments: `enum Color c { RED /* x */ };`
    is still the real variable (L-47 review). ⚠ The two-entry rule holds
    for a SCALAR only, so the declarator must be a plain name: an ARRAY
    (`enum Color cs[2] { RED, GREEN };`) is a real variable that takes any
    number of entries, and blanking its type lost the functions after it
    (review, round 2). A `qualified_identifier` is accepted, because a
    qualified underlying type (`: std::uint8_t`) moves into that slot and the
    name into an ERROR. In a class body that base parses as a bit-field whose
    width is `std::uint8_t{ A }`, so the list is read there.
    """
    head = node.child_by_field_name("type")
    if head is None or head.type != "enum_specifier" or head.child_by_field_name("body") is not None:
        return None
    macro = head.child_by_field_name("name")
    if macro is None or macro.type != "type_identifier":
        return None
    if node.type == "declaration":
        declarator = node.child_by_field_name("declarator")
        if declarator is None or declarator.type != "init_declarator":
            return None
        value = declarator.child_by_field_name("value")
        target = declarator.child_by_field_name("declarator")
        assigned = any(c.type == "=" for c in declarator.children)
    else:
        value = node.child_by_field_name("default_value")
        target = node.child_by_field_name("declarator")
        assigned = any(c.type == "=" for c in node.children)
        if value is None:
            value = _bitfield_brace_list(node)
    if value is None or value.type != "initializer_list" or assigned:
        return None
    if target is None or target.type not in _ENUM_MACRO_TARGETS:
        return None
    scoped = any(c.type in ("class", "struct") for c in head.children)
    entries = [c for c in value.named_children if c.type != "comment"]
    if not scoped and len(entries) < 2:
        return None
    return macro


def _bitfield_brace_list(field):
    """The `{ A }` of `enum class API E : std::uint8_t { A };` in a class
    body, which the grammar reads as the bit-field width `std::uint8_t{ A }`."""
    for child in field.children:
        parse_budget.checkpoint()
        if child.type == "bitfield_clause":
            for width in child.named_children:
                parse_budget.checkpoint()
                if width.type == "compound_literal_expression":
                    return width.child_by_field_name("value")
    return None


def _export_macro_spans(root) -> list:
    """Byte spans of the macro in every `class MACRO Name { ... }` (L-45).

    The grammar cannot know `LEVELDB_EXPORT` is a macro, so it reads
    `class LEVELDB_EXPORT` as a RETURN TYPE (a `class_specifier` named by the
    macro, with no body), `Name` as the declarator and the class body as a
    statement block: a `function_definition`. ⚠⚠ The discriminator REFUSES
    two shapes and accepts the rest, because each rule was wrong alone:
    - a declarator with a `function_declarator` in it is a real function
      (`class X make() {}`, `struct S *next(struct S*) {}`);
    - a `parenthesized_declarator` is a macro that TAKES ARGUMENTS
      (`struct ALIGN(16) V {`, `class API(x) D {`), and blanking only its name
      leaves `struct (16) V {`, a cast that loses every symbol `main` found.
    What the misparse gives a real exported class varies with its base: a
    bare `identifier`, but a `qualified_identifier` for `: public
    std::runtime_error` (gtest's `GoogleTestFailureException`) and other
    shapes for `Base<int>` or a specialisation head, so asking for the
    `identifier` alone left the commonest exported shape broken (review
    rounds 1 and 2 of L-45).
    """
    spans: list = []
    stack = [root]
    while stack:
        parse_budget.checkpoint()
        node = stack.pop()
        if node.type == "function_definition":
            head = node.child_by_field_name("type")
            if (
                head is not None
                and head.type in _C_FAMILY_MACRO_HEADS
                and head.child_by_field_name("body") is None
                and node.child_by_field_name("body") is not None
            ):
                macro = head.child_by_field_name("name")
                declarator = node.child_by_field_name("declarator")
                if (
                    macro is not None
                    and macro.type == "type_identifier"
                    and declarator is not None
                    and declarator.type != "parenthesized_declarator"
                    and not _has_descendant_of_type(declarator, "function_declarator")
                ):
                    spans.append(macro)
            continue
        if node.type in ("declaration", "field_declaration"):
            macro = _enum_macro(node)
            if macro is not None:
                spans.append(macro)
                continue
        # ⚠ A function body (`compound_statement`) is most of a file's nodes
        # and never holds an exported class head, so the scan does not enter
        # one. Class bodies ARE entered, so a nested exported class is found
        # once its enclosing head has been unmasked and re-parsed.
        stack.extend(c for c in node.children if c.type != "compound_statement")
    return spans


def _has_descendant_of_type(node, node_type: str) -> bool:
    stack = [node]
    while stack:
        parse_budget.checkpoint()
        current = stack.pop()
        if current.type == node_type:
            return True
        stack.extend(current.children)
    return False


def _parse_c_family(parser, source_bytes: bytes):
    """Parse C, C++ or Arduino, reading a class behind an export macro (L-45).

    Each macro token in a `class MACRO Name { ... }` head is blanked to spaces
    of the same length and the source re-parsed, so every byte offset holds:
    the walk still reads NAMES, SIGNATURES and CONTENT HASHES from the
    original `source_bytes`, and only the tree comes from the masked copy.
    ⚠ `__declspec(...)`, `[[attr]]` and `alignas(...)` parse correctly and are
    never blanked. ⚠ Each pass unmasks one layer: a second macro token in the
    same head, or an exported class nested inside another (its head sits in
    the outer class's misparsed body, which the scan does not enter), needs
    the next pass, so a head deeper than `_EXPORT_MACRO_PASSES` keeps the parse
    it had.
    """
    tree = parser.parse(source_bytes)
    masked = source_bytes
    for _ in range(_EXPORT_MACRO_PASSES):
        parse_budget.checkpoint()
        spans = _export_macro_spans(tree.root_node)
        if not spans:
            break
        buffer = bytearray(masked)
        for macro in spans:
            parse_budget.checkpoint()
            buffer[macro.start_byte:macro.end_byte] = b" " * (macro.end_byte - macro.start_byte)
            # Same length, same rows and columns: an exact edit, so the parser
            # re-reads only what the blanked tokens touch.
            tree.edit(
                start_byte=macro.start_byte,
                old_end_byte=macro.end_byte,
                new_end_byte=macro.end_byte,
                start_point=macro.start_point,
                old_end_point=macro.end_point,
                new_end_point=macro.end_point,
            )
        masked = bytes(buffer)
        tree = parser.parse(masked, tree)
    return tree


def _parse_cpp_symbols(source_bytes: bytes, filename: str) -> tuple[list[Symbol], Any]:
    """Parse C++ and auto-fallback to C for `.h` files with no C++ symbols.

    Returns (symbols, root_node) tuple so parse_file can call _extract_call_references.
    """
    cpp_spec = LANGUAGE_REGISTRY["cpp"]
    cpp_symbols: list[Symbol] = []
    cpp_error_nodes = 0
    cpp_tree: Any = None
    try:
        parser = get_parser(cpp_spec.ts_language)
        tree = _parse_c_family(parser, source_bytes)
        cpp_tree = tree
        cpp_error_nodes = _count_error_nodes(tree.root_node)
        _walk_tree(tree.root_node, cpp_spec, source_bytes, filename, "cpp", cpp_symbols, None)
    except Exception:
        cpp_error_nodes = 10**9

    # Non-headers are always C++.
    if not filename.lower().endswith(".h"):
        return cpp_symbols, cpp_tree

    # Header auto-detection: parse both C++ and C, prefer better parse quality.
    c_spec = LANGUAGE_REGISTRY.get("c")
    if not c_spec:
        return cpp_symbols, cpp_tree

    c_symbols: list[Symbol] = []
    c_error_nodes = 10**9
    c_tree: Any = None
    try:
        c_parser = get_parser(c_spec.ts_language)
        c_tree_obj = _parse_c_family(c_parser, source_bytes)
        c_tree = c_tree_obj
        c_error_nodes = _count_error_nodes(c_tree_obj.root_node)
        _walk_tree(c_tree_obj.root_node, c_spec, source_bytes, filename, "c", c_symbols, None)
    except Exception:
        c_error_nodes = 10**9

    # If only one parser yields symbols, use that parser's symbols.
    if cpp_symbols and not c_symbols:
        return cpp_symbols, cpp_tree
    if c_symbols and not cpp_symbols:
        return c_symbols, c_tree
    if not cpp_symbols and not c_symbols:
        return cpp_symbols, cpp_tree

    # ⚠⚠ The C++ parse holds a declaration only C++ has: C++ (LEDGER L-52),
    # whatever the error counts say. The C grammar reads `namespace n { class A { void
    # f(); }; }` WITHOUT an error, as a function `n` returning `namespace` with
    # a function `A` nested in it, and that misparse has MORE symbols than the
    # class, so the count below chose it and a declaration-only header lost
    # every class. A C++-only node outside an ERROR is structural evidence,
    # where the lexical markers below are substrings (`class ` in a comment).
    # ⚠ Ahead of the error comparison, not only on a tie: a Qt `signals:`
    # section costs the C++ parse one ERROR and none in C, and the class was
    # lost the same way (review of L-52). On lua and redis the construct fires
    # in no header the error count had given to C.
    if cpp_tree is not None and _has_cpp_only_construct(cpp_tree.root_node):
        return cpp_symbols, cpp_tree

    # Both yielded symbols: choose fewer parse errors first, then richer symbol output.
    if c_error_nodes < cpp_error_nodes:
        return c_symbols, c_tree
    if cpp_error_nodes < c_error_nodes:
        return cpp_symbols, cpp_tree

    # Same error quality: use lexical signal to break ties for `.h`.
    if _looks_like_cpp_header(source_bytes):
        if len(cpp_symbols) >= len(c_symbols):
            return cpp_symbols, cpp_tree
    else:
        return c_symbols, c_tree

    if len(c_symbols) > len(cpp_symbols):
        return c_symbols, c_tree

    return cpp_symbols, cpp_tree


def _python_parameter_count(node) -> Optional[int]:
    """Count supported declared bindings, or leave the whole symbol to the estimator."""
    parameters = node.child_by_field_name("parameters")
    if (
        parameters is None or parameters.type != "parameters"
        or parameters.is_missing or parameters.has_error
    ):
        return None

    count = 0
    for parameter in parameters.named_children:
        parse_budget.checkpoint()
        if parameter.is_missing or parameter.has_error:
            return None
        if parameter.type in ("positional_separator", "keyword_separator", "comment"):
            continue
        if parameter.type in ("identifier", "list_splat_pattern", "dictionary_splat_pattern"):
            binding = parameter
        elif parameter.type in ("default_parameter", "typed_default_parameter"):
            binding = parameter.child_by_field_name("name")
            if parameter.child_by_field_name("value") is None:
                return None
            if (
                parameter.type == "typed_default_parameter"
                and parameter.child_by_field_name("type") is None
            ):
                return None
            if binding is None or binding.type != "identifier":
                return None
        elif parameter.type == "typed_parameter":
            annotation = parameter.child_by_field_name("type")
            children = [child for child in parameter.named_children if child.type != "comment"]
            # The grammar puts one binding before the separately fielded type.
            if annotation is None or len(children) != 2 or children[1] != annotation:
                return None
            binding = children[0]
        else:
            return None

        if binding.type in ("list_splat_pattern", "dictionary_splat_pattern"):
            children = [child for child in binding.named_children if child.type != "comment"]
            if len(children) != 1:
                return None
            binding = children[0]
        if binding.type != "identifier" or binding.is_missing:
            return None
        count += 1
    return count


def _walk_tree(
    node,
    spec: LanguageSpec,
    source_bytes: bytes,
    filename: str,
    language: str,
    symbols: list,
    parent_symbol: Optional[Symbol] = None,
    scope_parts: Optional[list[str]] = None,
    class_scope_depth: int = 0,
    call_types: Optional[set[str]] = None,
    calls: Optional[list] = None,
    parent_is_container: bool = False,
    adopted: tuple = (),
    qualified_records: Optional[dict] = None,
    python_parameter_counts: Optional[dict[int, int]] = None,
):
    """Recursively walk the AST and extract symbols.

    *qualified_records* maps the id of each C++ type defined with a qualified
    name (`class W::I {}`, L-46) to every set of enclosing namespaces it was
    defined in, shared by the whole walk: its qualifier may name a class, so only
    those enclosing namespaces are evidence of a namespace.

    *adopted* are sibling nodes walked as if they were `node`'s own last
    children: a Kotlin accessor the grammar spilled out of its property
    (#858, `_kotlin_adopted_accessors`).

    When *call_types* and *calls* are provided, also collects call sites
    (byte_offset, called_name) in a single pass — no second AST walk needed.

    *parent_is_container* is True when ``parent_symbol`` is a type/class
    container (a ``spec.container_node_types`` node), which is what promotes a
    child function to a method. It stays False when the parent is another
    function, so nested/closure functions keep kind='function' (audit V7).
    """
    # A tree can hold millions of nodes and few symbols (a generated table, a
    # data literal), so the walk checks its file's deadline itself (L-116).
    parse_budget.checkpoint()

    # Dart: function_signature inside method_signature is handled by method_signature
    if node.type == "function_signature" and node.parent and node.parent.type == "method_signature":
        return

    is_cpp = language in ("cpp", "arduino")
    if qualified_records is None:
        qualified_records = {}
    local_scope_parts = scope_parts or []
    next_parent = parent_symbol
    next_class_scope_depth = class_scope_depth
    next_is_container = parent_is_container

    if is_cpp and node.type == "namespace_definition":
        ns_name = _extract_cpp_namespace_name(node, source_bytes)
        if ns_name:
            # ⚠ `namespace a::b { }` (C++17) is TWO scopes, spelled like
            # `namespace a { namespace b { } }`: one part `a::b` named its
            # members `a::b.A` beside the nested form's `a.b.A`, and no
            # qualified lookup could match it (review of L-07). C++20's
            # `a::inline b` names `b`.
            parts = [p.strip().removeprefix("inline ").strip() for p in ns_name.split("::")]
            local_scope_parts = [*local_scope_parts, *(p for p in parts if p)]

    # Collect call sites during the same walk (when enabled)
    if call_types is not None and calls is not None and node.type in call_types:
        _record_call(node, source_bytes, calls)

    # Check if this node is a symbol
    # #830: a C-family type specifier WITHOUT a body is a mention of a type,
    # not a declaration of one, and it is filtered here -- at the one site
    # every spec's symbol node passes through -- so `C_SPEC`, `CPP_SPEC` and
    # `ARDUINO_SPEC` (three copies of one grammar shape) all inherit the rule.
    if node.type in spec.symbol_node_types and not _is_bodiless_type_specifier(node):
        # C++ declarations include non-function declarations. Filter those out.
        # #835: C reads the same `declaration` row as C++ now, through the
        # same gate, so a third copy of the prototype filter cannot drift.
        if not (
            (is_cpp or language == "c")
            and node.type in {"declaration", "field_declaration"}
            and not _is_c_family_function_declaration(node, language)
        ):
            # #833 review: a block-scope PROTOTYPE (`void f() { void inner(int); }`)
            # declares a namespace-scope function, so it stays at file scope
            # with no owner, exactly as `main` answered it; the function body
            # owns every DEFINITION in it, never this. C's block-scope
            # prototype declares an external function the same way (#835).
            block_scope_prototype = (
                (is_cpp or language == "c")
                and node.type == "declaration"
                and parent_symbol is not None
                and parent_symbol.kind in ("function", "method")
            )
            symbol = _extract_symbol(
                node,
                spec,
                source_bytes,
                filename,
                language,
                None if block_scope_prototype else parent_symbol,
                local_scope_parts,
                0 if block_scope_prototype else class_scope_depth,
                parent_is_container,
            )
            if symbol and is_cpp and parent_symbol is None and symbol.kind == "function":
                symbol = _cpp_out_of_class_member(
                    node, symbol, source_bytes, filename, local_scope_parts, symbols,
                    qualified_records,
                )
            if symbol and is_cpp and parent_symbol is None and node.type in _C_FAMILY_MACRO_HEADS:
                qualified = _cpp_qualified_record(
                    node, symbol, source_bytes, filename, local_scope_parts, symbols
                )
                if qualified is not symbol:
                    # A list: `#ifdef` branches can define one type twice
                    # in two scopes (review of L-46).
                    qualified_records.setdefault(qualified.id, []).append(tuple(local_scope_parts))
                symbol = qualified
            if symbol:
                symbols.append(symbol)
                if (
                    python_parameter_counts is not None
                    and language == "python" and node.type == "function_definition"
                ):
                    parameter_count = _python_parameter_count(node)
                    if parameter_count is not None:
                        # The list retains this exact instance through ID disambiguation.
                        python_parameter_counts[id(symbol)] = parameter_count
                # #823: `typedef int A, B;` binds N names and the node yields
                # one symbol. The others are that symbol under each remaining
                # declarator's name -- the DECLARATION's bytes for every name,
                # deliberately (a C declarator does not carry the base type
                # that says what the name is; the decision is recorded in
                # `tests/test_a_c_typedef_binds_every_name.py`). #852: a
                # prototype list (`int f(int), g(int);`) the same way.
                for extra in _extra_declared_names(node, spec, source_bytes, filename):
                    parse_budget.checkpoint()
                    prefix = symbol.qualified_name[: len(symbol.qualified_name) - len(symbol.name)]
                    qualified = prefix + extra
                    symbols.append(
                        dataclasses.replace(
                            symbol,
                            name=extra,
                            qualified_name=qualified,
                            id=make_symbol_id(filename, qualified, symbol.kind),
                            keywords=list(symbol.keywords),
                            decorators=list(symbol.decorators),
                            call_references=list(symbol.call_references),
                        )
                    )
                if is_cpp:
                    # `typedef struct { int x; } Point;` -- the struct has no
                    # name of its own, so the typedef's is the owner (#755).
                    # ⚠⚠ #833/#798: a FUNCTION BODY is a scope too. Without
                    # this, a type declared inside a free function was
                    # published at file scope with no owner (C qualified the
                    # same bytes under the function), and inside a member
                    # function it was qualified under the CLASS (`K.L`) as if
                    # `K` declared it. The body counts as one class-scope
                    # level for `kind`: the only function DEFINITION a C++
                    # function body can hold is a method of a local class (a
                    # block-scope prototype is exempted above).
                    if (
                        _is_cpp_type_container(node)
                        or _cpp_typedef_of_anonymous_type(node)
                        or node.type == "function_definition"
                    ):
                        next_parent = symbol
                        next_class_scope_depth = class_scope_depth + 1
                else:
                    next_parent = symbol
                    next_is_container = node.type in spec.container_node_types
                # Python class state (#355, widened to every class by #784):
                # each class-body binding is a child symbol, so an outline
                # exposes the class contract and not just its name.
                if language == "python" and node.type == "class_definition":
                    symbols.extend(
                        _extract_python_class_fields(node, symbol, source_bytes, filename, language)
                    )

    # ⚠⚠ A container becomes a parent above only if it EMITTED a symbol, and
    # `impl_item` deliberately emits none -- so without this its methods walk
    # out with no scope at all. Measured on ripgrep at the pinned fidelity SHA:
    # 1,331 of 3,514 symbols (37.9%), across 44 of 110 files, shared a bare
    # name with another symbol in the SAME file. `crates/core/flags/defs.rs`
    # alone repeated `is_switch` 108 times, one per flag.
    if language == "rust" and node.type == "impl_item":
        impl_scope = _rust_impl_scope(node, source_bytes, filename)
        if impl_scope is not None:
            next_parent = impl_scope
            next_is_container = True

    # A class EXPRESSION is a class named by its binder (#803).
    #
    # ⚠⚠ One nothing binds keeps exactly what it always published: its methods
    # bare at module level, or qualified under the enclosing function (the
    # TypeScript mixin, `return class extends Base { ... }`, is the stock
    # case). Withholding them was tried and made `search_symbols` return a
    # confident ABSENT for a method that exists and that `main` found -- a
    # false absence claim is worse than lexical nesting (found in review).
    # Its fields stay withheld (#781), unchanged.
    if node.type == "class" and language in _JS_BINDING_LANGUAGES:
        binder = _js_class_expression_binder(node, source_bytes)
        if binder is not None and binder is not _JS_CLASS_IN_FIELD:
            class_symbol = _js_class_expression_symbol(
                node, binder, spec, source_bytes, filename, language, parent_symbol
            )
            symbols.append(class_symbol)
            next_parent = class_symbol
            next_is_container = True

    # Check for arrow/function-expression variable assignments in JS/TS
    if node.type == "variable_declarator" and language in ("javascript", "typescript", "tsx"):
        var_func = _extract_variable_function(
            node, spec, source_bytes, filename, language, parent_symbol
        )
        if var_func:
            symbols.append(var_func)

    # `res.send = function () {}`, `exports.f = () => {}`, `Foo.prototype.m =
    # function () {}` at module scope (L-263).
    if (
        node.type == "assignment_expression"
        and parent_symbol is None
        and language in _JS_BINDING_LANGUAGES  # the set settling reads
    ):
        member_func = _extract_member_assignment_function(
            node, spec, source_bytes, filename, language
        )
        if member_func:
            symbols.append(member_func)

    # Check for constant patterns (top-level assignments with UPPER_CASE names)
    #
    # ⚠⚠ **The `parent_symbol is None` gate is what keeps LOCALS out**, and it is
    # kept. `_CLASS_SCOPED_CONSTANT_LANGUAGES` widens it to a CONTAINER parent
    # only, never to a function parent, for languages whose constants cannot be
    # written at file scope at all: a Java constant is a `static final` field, so
    # under the unwidened gate `field_declaration` sat in `constant_patterns`
    # while being unreachable by construction (#428).
    #
    # ⚠ **Declined: relaxing this to `parent_is_container` for EVERY language.**
    # It reads like the general fix and it is a different change -- Python class
    # bodies, JS class fields and PHP class constants would all start emitting
    # constants they never have, moving symbol counts in every index and every
    # published dead-code grade. One named set, extended per language with a
    # sample in tests/test_constant_extraction_guard.py, keeps the blast radius
    # equal to the defect.
    #
    # ⚠⚠ **Kotlin asks the locality predicate HERE TOO, and leaving it to the
    # scope gate alone published locals as class constants.** An `init` block
    # and a secondary constructor are not symbols, so `parent_symbol` is still
    # the class and `parent_is_container` is still True inside them: once
    # kotlin joined `_CLASS_SCOPED_CONSTANT_LANGUAGES`, `class A { init { val
    # MAX_I = 1 } }` emitted `MAX_I` as a constant belonging to `A`. Proven new
    # in that change by removing the language from the set in memory, where it
    # yields nothing. The two channels were disagreeing about the same node
    # while `kotlin_property_is_constant` claimed to be the one answer both
    # ask -- so now both ask BOTH predicates. Found in review.
    if node.type in spec.constant_patterns and (
        parent_symbol is None
        or (parent_is_container and language in _CLASS_SCOPED_CONSTANT_LANGUAGES)
        or language in _FUNCTION_SCOPED_CONSTANT_LANGUAGES
    ) and not (
        language == "kotlin"
        and node.type == "property_declaration"
        and kotlin_property_is_local(node)
    ):
        consts = _extract_constants(node, spec, source_bytes, filename, language)
        # ⚠⚠ `_constant_symbol` hardcodes `qualified_name = name` and takes no
        # parent, so a `const` declared inside `impl HyperlinkFormat` came out
        # as a bare `BORROWED`. Qualifying at the CALL SITE is right --
        # `_walk_tree` is the only place that knows the parent -- but it was
        # written as `if language == "rust"`, and Java's `static final` field,
        # PHP's class `const` and Kotlin's `const val` reach this same line
        # through the gate above and came out bare (#780, #783). A guard written
        # against a spelling is fixed for that spelling only.
        #
        # ⚠⚠ **`parent_symbol is not None` is the whole condition, and it cannot
        # widen what is EXTRACTED.** The gate above already decided that; every
        # constant reaching here with a parent is one the gate admitted, so a
        # file-scope constant still has nothing to be owned by and keeps its
        # bare name. Naming languages here a second time would be the same
        # defect in a new spelling.
        #
        # ⚠ The FIELD channel eight lines below has qualified unconditionally
        # since #735 for exactly this reason. Both halves of Java's
        # `field_declaration` answer to one rule now.
        if parent_symbol is not None:
            for c in consts:
                parse_budget.checkpoint()
                c.qualified_name = f"{parent_symbol.qualified_name}.{c.name}"
                c.id = make_symbol_id(filename, c.qualified_name, "constant")
                c.parent = parent_symbol.id
        symbols.extend(consts)

    # Fields: declarations that bind N names and are not symbols in their own
    # right (#735).
    #
    # ⚠⚠ **Qualified HERE, unconditionally, because a field with no owner is the
    # defect one language over.** #698's complaint was that an unindexed
    # `abstract class` left its methods with no owner; a Java field published as
    # a bare `balance` is the same answer to the same question. `_walk_tree` is
    # the only place that knows the parent, which is why `_field_symbol` cannot
    # be correct on its own -- unlike `_constant_symbol`, whose bare name is
    # right for the file-scope languages it was written for and wrong only for
    # Rust.
    #
    # ⚠ There is no top-level field in Java -- a field is always in a type body
    # -- so `parent_symbol is None` means the owner failed to parse, and a bare
    # name is better than dropping the declaration.
    if node.type in spec.field_patterns:
        fields = _extract_fields(node, spec, source_bytes, filename, language)
        # ⚠ Two ownership guards, one per language family, and both answer the
        # same question: is there a symbol to own this member? A member with no
        # owner is #698's defect, so each withholds rather than guessing.
        if language in _CPP_FIELD_LANGUAGES and not _cpp_member_has_an_owner(node):
            # A file-scope or function-local object of an ANONYMOUS type (#755).
            fields = []
        if language in _JS_BINDING_LANGUAGES and (
            parent_symbol is None or parent_symbol.kind != "class"
        ):
            # A class EXPRESSION has no symbol, so its field would be published
            # bare, or under whatever function encloses it (#781, #803).
            fields = []
        if parent_symbol is not None:
            for f in fields:
                parse_budget.checkpoint()
                f.qualified_name = f"{parent_symbol.qualified_name}.{f.name}"
                # ⚠ `f.kind`, never the literal "field": the id must agree with
                # the kind the symbol carries, and this channel emits `property`
                # for PHP (#743). A hardcoded kind here would mint
                # `C.prop#field` for a symbol whose kind says `property`, which
                # is an id nothing can look up.
                f.id = make_symbol_id(filename, f.qualified_name, f.kind)
                f.parent = parent_symbol.id
        symbols.extend(fields)
        # `struct { int ax; } inst;` -- the members are reached as `inst.ax`,
        # so the declarator owns them. With NO declarator (an anonymous union)
        # `fields` is empty and they stay with the enclosing class, which is
        # the language's own rule in both cases. ⚠ `} a, b;` has two holders
        # and one declaration: the FIRST owns the members, one symbol per
        # source declaration, and `b` is a field with none.
        if fields and _cpp_field_holds_an_anonymous_type(node, language):
            next_parent = fields[0]

    # A TypeScript constructor PARAMETER PROPERTY is a member of the class
    # (#802): `constructor(private readonly svc: Svc) {}` declares and assigns
    # `svc`, the idiomatic Angular/NestJS injection. ⚠⚠ The owner is the CLASS:
    # `parent_symbol` here is the constructor method, so the field channel's
    # qualification would publish `Audit.constructor.svc`.
    if language in _TS_PARAMETER_PROPERTY_LANGUAGES and node.type in _TS_PARAMETER_NODE_TYPES:
        member = _ts_parameter_property(node, parent_symbol, symbols, source_bytes, filename, language)
        if member is not None:
            symbols.append(member)

    # Mutable module-level bindings: a JS/TS `let` or `var` (#741, #742) and
    # Go's package-level `var` (#731).
    #
    # ⚠⚠ **No owner is attached here, and that is the difference from the
    # field channel above.** A field belongs to the type that declares it, so a
    # bare name is the defect one language over (#698). A module-level binding
    # belongs to no type -- qualifying it against `parent_symbol` would invent
    # an owner. No JS member position for a binding has a `parent_symbol` at
    # all (a TS namespace is in no spec's `container_node_types`), so a
    # qualification loop here would be a parameter that is present and does
    # nothing.
    #
    # ⚠⚠ **No scope gate HERE either: locality is each language's own
    # predicate, asked on the declaration's PARENT NODE.** `parent_symbol is
    # None` -- the gate the constant channel above uses -- cannot see a block,
    # so it published `if (x) { const BLOCKY = 1; }` as module state, and
    # repeating it here would publish a `let` in every `if` body in every JS
    # file (#732 round 3, one language over). `js_binding_is_member` and
    # `go_var_is_package_level` are those predicates; both keep a
    # FUNCTION-local binding out of the channel entirely rather than giving it
    # the enclosing function as a parent.
    if node.type in spec.variable_patterns:
        symbols.extend(_extract_variables(node, spec, source_bytes, filename, language))

    # A JS/TS class field INITIALIZER is not the class body. Everything the
    # initializer contains is attributed to the field, never to the class.
    #
    # `class Host { handlers = { onDone(){} } }` puts a `method_definition`
    # under `Host` -- the grammar uses that node type for object-literal
    # shorthand as well as for real methods, and the only discriminator is the
    # parent. Left alone it yields `Host.onDone`, a member `Host` does not
    # declare. A free `function_declaration` in an arrow initializer has the
    # same symptom by a different route: a field initializer is not a scope
    # boundary, so `parent_is_container` survives into it and promotes the
    # function to a method.
    #
    # A real class method is a DIRECT child of `class_body` and never reaches
    # here, so declared members are untouched. Object literals inside a
    # FUNCTION are also untouched: `pluginCreator.prepare` is ordinary lexical
    # nesting, the same shape Python already emits for `Host.real.inner`.
    if (
        language in ("javascript", "typescript", "tsx")
        and node.type in _JS_CLASS_FIELD_NODE_TYPES
        and parent_symbol is not None
    ):
        field_scope = _js_field_scope(node, parent_symbol, source_bytes, language)
        if field_scope is not None:
            next_parent = field_scope
            next_is_container = False

    # Recurse into children. #858: a Kotlin accessor spilled into a following
    # sibling is walked as its property's own child, and skipped here.
    # ⚠ Only where a property can sit, loop and all: the bookkeeping cost
    # every language ~10% of `parse_file` when it ran for all of them (review
    # round 1), and Kotlin ~31% when it ran at every Kotlin node (round 2).
    spilled = (
        _kotlin_adopted_accessors(node.children, source_bytes)
        if language == "kotlin" and node.type in _KOTLIN_PROPERTY_PARENTS
        else None
    )
    if spilled:
        taken = {n.id for nodes in spilled.values() for n in nodes}
        for child in node.children:
            parse_budget.checkpoint()
            if child.id in taken:
                continue
            accessors = spilled.get(child.id, ())
            before = len(symbols)
            _walk_tree(
                child, spec, source_bytes, filename, language, symbols,
                next_parent, local_scope_parts, next_class_scope_depth,
                call_types, calls, next_is_container, accessors,
                qualified_records,
                python_parameter_counts=python_parameter_counts,
            )
            if accessors:
                _kotlin_cover_adopted(symbols, before, child, accessors[-1], source_bytes)
    else:
        # A Kotlin property walks its adopted accessors as its last children.
        for child in (*node.children, *adopted) if adopted else node.children:
            _walk_tree(
                child,
                spec,
                source_bytes,
                filename,
                language,
                symbols,
                next_parent,
                local_scope_parts,
                next_class_scope_depth,
                call_types,
                calls,
                next_is_container,
                qualified_records=qualified_records,
                python_parameter_counts=python_parameter_counts,
            )

    # #835: at the ROOT, once the whole tree is walked, so every caller of
    # this walk (the `.c` path and the `.h`-as-C fallback alike) inherits it.
    if language == "c" and node.parent is None:
        symbols[:] = _drop_redundant_c_prototypes(symbols, source_bytes)


# Class field declarations in the JS grammar (`field_definition`) and the
# TS/TSX grammars (`public_field_definition`). Both hold the initializer whose
# contents must not be attributed to the enclosing class.
_JS_CLASS_FIELD_NODE_TYPES = frozenset({"field_definition", "public_field_definition"})


def _rust_impl_type_name(node, source_bytes: bytes) -> Optional[str]:
    """The name of the type an `impl` block implements FOR.

    ⚠⚠ The `type` field, never the `trait` field. In `impl Display for Foo`
    the methods belong to `Foo` -- `Display` is which contract they satisfy,
    not who owns them. Keying on the trait puts every type's `fmt` in one
    bucket named `Display`, which is the same collision one level over.

    Unwraps the four shapes tree-sitter produces for that field:
    `Foo`, `Foo<'a, T>` (generic_type), `dyn Speak` (dynamic_type) and
    `Mod::Nested` (scoped_type_identifier, kept whole -- it is how Rust
    spells the name).
    """
    ty = node.child_by_field_name("type")
    seen = 0
    while ty is not None and seen < 8:
        parse_budget.checkpoint()
        seen += 1
        if ty.type == "generic_type":
            ty = ty.child_by_field_name("type")
        elif ty.type in ("reference_type", "dynamic_type"):
            inner = ty.child_by_field_name("type")
            if inner is None:
                # `dyn Speak` exposes no `type` field in some grammar
                # versions; fall back to the last named child.
                inner = ty.named_children[-1] if ty.named_children else None
            if inner is None or inner is ty:
                break
            ty = inner
        else:
            break
    if ty is None:
        return None
    text = source_bytes[ty.start_byte:ty.end_byte].decode("utf-8", errors="replace")
    # `impl Matcher for (u8, u8)` -> `(u8,u8)`. Whitespace inside a type is the
    # author's formatting, not part of the name, and leaving it in makes the
    # owner unquotable and unstable across reformatting.
    return " ".join(text.split()).replace(" ", "") or None


def _rust_impl_scope(node, source_bytes: bytes, filename: str) -> Optional[Symbol]:
    """A naming scope for the inside of an `impl` block.

    Returns a ``Symbol`` used ONLY as a `parent_symbol` while walking the
    block -- it is never appended, so this adds no symbol and changes no
    count. That is the whole reason it exists: `impl Foo` is a naming SCOPE,
    not a definition. Rust has no `impl` you can import, `syn` does not treat
    one as an item, and emitting it would both duplicate `struct Foo` and
    register as a fabrication against the fidelity oracle.

    ⚠ `id` is the id the TYPE symbol carries when it lives in this file, so a
    method's `parent` edge points at the struct/enum it hangs off. Across
    files the edge does not resolve, which is the ordinary condition for any
    cross-file parent.
    """
    name = _rust_impl_type_name(node, source_bytes)
    if not name:
        return None
    return Symbol(
        id=make_symbol_id(filename, name, "type"),
        file=filename,
        name=name,
        qualified_name=name,
        kind="type",
        language="rust",
        signature="",
    )


#: Expression wrappers a binder is read THROUGH: `(class {})`, and TS's
#: `class {} as X`, `satisfies X`, `!` and `<T>(class {})`.
_JS_EXPRESSION_WRAPPERS = frozenset({
    "parenthesized_expression", "as_expression", "satisfies_expression",
    "non_null_expression", "type_assertion",
})

#: The binder answer for a class expression in a class-field initializer,
#: whose members `_js_field_scope` already qualifies under the field.
_JS_CLASS_IN_FIELD = object()


def _js_class_expression_binder(node, source_bytes: bytes):
    """What binds this JS/TS class EXPRESSION: `(name, span_node)`, None, or
    `_JS_CLASS_IN_FIELD` (#803).

    ⚠⚠ A class expression is named by its BINDER, the way `const d =
    function inner() {}` is already `d`: a declarator's name (its inner name
    is visible only inside the class), `default` for an anonymous `export
    default class`, and the property for `obj.P = class {}`, with
    `module.exports = class {}` read as the CommonJS default export (a NAMED
    default export keeps its own name, as `export default class Named {}`
    does). The span
    is the binder's statement, as for a `const f = () => ...` function.

    ⚠ None means NOTHING binds it (`new (class {})()`, `return class {}`, an
    argument, an object-literal value, a destructuring target): there is no
    name to borrow, so no class symbol, and its members keep what they always
    published (see `_walk_tree`).
    """
    child = node
    up = node.parent
    while up is not None and up.type in _JS_EXPRESSION_WRAPPERS:
        parse_budget.checkpoint()
        child, up = up, up.parent
    if up is None:
        return None

    def _is(field_node) -> bool:
        return field_node is not None and (field_node.start_byte, field_node.end_byte) == (
            child.start_byte, child.end_byte,
        )

    def _text(n) -> str:
        return source_bytes[n.start_byte:n.end_byte].decode("utf-8", "replace")

    def _default() -> str:
        # A NAMED default export keeps its name, as `export default class
        # Named {}` is `Named` (review round 2): `module.exports = class
        # UserService {}` is the ordinary CommonJS spelling, and `default`
        # there made `UserService` absent.
        own = node.child_by_field_name("name")
        return _text(own) if own is not None else "default"

    if up.type in _JS_CLASS_FIELD_NODE_TYPES:
        return _JS_CLASS_IN_FIELD
    if up.type == "variable_declarator" and _is(up.child_by_field_name("value")):
        name_node = up.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            return None
        span = _js_binding_span_node(up)
        if span is not up and span.parent is not None and span.parent.type == "export_statement":
            span = span.parent
        return _text(name_node), span
    # `export default class {}`, and TS's `export = class {}` (the CommonJS
    # default export, as `module.exports` below).
    if up.type == "export_statement" and any(c.type in ("default", "=") for c in up.children):
        return _default(), up
    if up.type == "assignment_expression" and _is(up.child_by_field_name("right")):
        left = up.child_by_field_name("left")
        span = up.parent if up.parent is not None and up.parent.type == "expression_statement" else up
        if left is not None and left.type == "identifier":
            return _text(left), span
        if left is not None and left.type == "member_expression":
            obj = left.child_by_field_name("object")
            prop = left.child_by_field_name("property")
            if prop is None or prop.type != "property_identifier":
                return None
            if obj is not None and _text(obj) == "module" and _text(prop) == "exports":
                return _default(), span
            return _text(prop), span
    return None


def _js_class_expression_symbol(
    node,
    binder: tuple,
    spec: LanguageSpec,
    source_bytes: bytes,
    filename: str,
    language: str,
    parent_symbol: Optional[Symbol],
) -> Symbol:
    """The `class` symbol a bound JS/TS class expression declares (#803)."""
    name, span = binder
    qualified_name = f"{parent_symbol.qualified_name}.{name}" if parent_symbol else name
    symbol_bytes = source_bytes[span.start_byte:span.end_byte]
    # The header up to the body, as a class declaration's signature is
    # (`class D extends Base`), never the body itself.
    body = next((c for c in node.children if c.type == "class_body"), None)
    header_end = body.start_byte if body is not None else node.end_byte
    signature = " ".join(
        source_bytes[span.start_byte:header_end].decode("utf-8", "replace").split()
    )
    return Symbol(
        id=make_symbol_id(filename, qualified_name, "class"),
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind="class",
        language=language,
        signature=signature,
        docstring=_extract_docstring(span, spec, source_bytes),
        parent=parent_symbol.id if parent_symbol else None,
        line=span.start_point[0] + 1,
        end_line=span.end_point[0] + 1,
        byte_offset=span.start_byte,
        byte_length=span.end_byte - span.start_byte,
        content_hash=compute_content_hash(symbol_bytes),
    )


def _js_field_scope(node, parent_symbol: Symbol, source_bytes: bytes, language: str):
    """A naming scope for the inside of a class field initializer.

    Returns a ``Symbol`` used ONLY as a `parent_symbol` while walking the
    initializer -- it is never appended to the symbol list, so this adds no
    symbol and changes no count. `parent` still points at the class, keeping
    the graph edge from the class to whatever the field holds.

    ⚠ The two grammars disagree on the field name's field name: JS exposes it
    as ``property``, TS/TSX as ``name``. Reading only one silently leaves the
    other language unfixed -- which it did, until a TSX case caught it.

    A computed key (`[expr] = ...`) keeps its brackets verbatim, matching how
    a computed METHOD name is already stored. It is not a resolvable
    identifier either way, and blocking the class attribution still matters.
    Returns ``None`` only when no key node exists at all.
    """
    name_node = node.child_by_field_name("property") or node.child_by_field_name("name")
    if name_node is None or name_node.type not in (
        "property_identifier",
        "private_property_identifier",
        "computed_property_name",
    ):
        return None
    field_name = source_bytes[name_node.start_byte:name_node.end_byte].decode(
        "utf-8", errors="replace"
    ).strip()
    if not field_name:
        return None
    return Symbol(
        id=parent_symbol.id,
        file=parent_symbol.file,
        name=field_name,
        qualified_name=f"{parent_symbol.qualified_name}.{field_name}",
        kind="constant",
        language=language,
        signature="",
    )


def _detect_interface_keywords(node, language: str) -> list[str]:
    """Tag interface/trait/abstract symbols for dispatch resolution.

    Returns a list of keywords (e.g. ["interface"], ["trait"], ["abstract"])
    to store in Symbol.keywords.  Returns [] for non-interface symbols.
    """
    ntype = node.type

    # Go: a type_spec whose value is interface_type.
    # ⚠ The SPEC, since #817 made it the symbol node. Reading the declaration
    # here would tag every type in a grouped block as an interface as soon as
    # ONE of them was -- the keyword is a property of the spec, and it only
    # looked like a property of the declaration while a declaration yielded one
    # symbol.
    if language == "go" and ntype == "type_spec":
        return ["interface"] if any(
            child.type == "interface_type" for child in node.children
        ) else []

    # Rust: trait_item is always a trait definition
    if language == "rust" and ntype == "trait_item":
        return ["trait"]

    # TypeScript / JavaScript: interface_declaration, or an abstract class.
    # ⚠ TypeScript is the one language here whose grammar answers "is this
    # class abstract?" with a NODE TYPE rather than a modifier child, so the
    # Java/C# shape below cannot find it and a scan for an `abstract` modifier
    # returns [] on a class that plainly is one (#698). Dispatch resolution
    # reads these keywords, so without this the class the spec fix just made
    # visible arrives mislabelled as concrete.
    if language in ("typescript", "javascript", "tsx"):
        if ntype == "interface_declaration":
            return ["interface"]
        if ntype == "abstract_class_declaration":
            return ["abstract"]

    # Java: interface_declaration, or class with "abstract" modifier
    if language == "java":
        if ntype == "interface_declaration":
            return ["interface"]
        if ntype == "class_declaration":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "modifiers":
                    for mod in child.children:
                        parse_budget.checkpoint()
                        if mod.type == "abstract":
                            return ["abstract"]
            return []
        return []

    # C#: interface_declaration, or class with "abstract" modifier
    if language == "csharp":
        if ntype == "interface_declaration":
            return ["interface"]
        if ntype == "class_declaration":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "modifier" and child.text and child.text.decode("utf-8", errors="replace") == "abstract":
                    return ["abstract"]
            return []
        return []

    # PHP: interface_declaration or trait_declaration
    if language == "php":
        if ntype == "interface_declaration":
            return ["interface"]
        if ntype == "trait_declaration":
            return ["trait"]
        return []

    return []


def _extract_symbol(
    node,
    spec: LanguageSpec,
    source_bytes: bytes,
    filename: str,
    language: str,
    parent_symbol: Optional[Symbol] = None,
    scope_parts: Optional[list[str]] = None,
    class_scope_depth: int = 0,
    parent_is_container: bool = False,
) -> Optional[Symbol]:
    """Extract a Symbol from an AST node."""
    kind = spec.symbol_node_types[node.type]
    # ⚠⚠ A member you can reassign is not a constant (#769, #770, #787, #788).
    # `symbol_node_types` maps a node type to a LITERAL kind, so four specs
    # answered `constant` for every member they bound without ever consulting
    # the declaration's own keyword. Refined here, at the one place the mapped
    # kind is first read, rather than in four callers.
    if kind in STATE_KINDS:
        refine = _STATE_KIND_REFINERS.get(language)
        if refine is not None:
            kind = refine(node, source_bytes) or kind
        # ⚠⚠ A MEMBER word for something that belongs to no type is the other
        # half of #769's own sentence: "`variable` is the module-scope word and
        # a class member belongs to a type." `KIND_ORDER` says the same where
        # `variable` is defined -- reusing `property` for a top-level binding
        # "would mix module bindings into every consumer asking about a class's
        # members." The first draft of #769/#787 took the class half and left a
        # Swift top-level `var` reading `property` with `parent=None`.
        #
        # ⚠⚠ The condition is NO TYPE TO OWN IT, which is wider than module
        # scope and deliberately so: `parent_is_container` is false for a
        # FUNCTION parent too, so a mutable local (`func f() { var v = 3 }`)
        # takes `variable` with its function as parent. That is the right answer
        # -- a local is not a member of anything -- and it is asserted, because
        # an earlier draft of this comment said "module scope" while the branch
        # fired on locals, and a comment that describes a narrower rule than the
        # code is how the next reader writes the wrong test. Java, PHP and C++
        # fields are unaffected by construction -- their declarations only occur
        # inside a type -- and `field_patterns` is a different code path.
        if (
            kind in _MEMBER_ONLY_STATE_KINDS
            and not parent_is_container
            and language in _MODULE_SCOPE_VARIABLE_LANGUAGES
        ):
            kind = "variable"
        # Kotlin has no refiner that settles immutability first, so it answers
        # both halves itself, keyed on the node's own scope (#807).
        if language == "kotlin" and kind == "property":
            kind = kotlin_file_scope_binding_kind(node, source_bytes) or kind

    # Extract name first. A cleanly-named symbol is kept even when a syntax
    # error sits deeper in its body: the old blanket `node.has_error` bail
    # erased an entire class when one method was mid-edit and declassed the
    # surviving siblings (audit V8). A node whose own identifier is unparseable
    # returns no name here and is still dropped.
    name = _extract_name(node, spec, source_bytes)
    if not name:
        return None

    # Build qualified name
    if language in ("cpp", "arduino"):
        if parent_symbol:
            qualified_name = f"{parent_symbol.qualified_name}.{name}"
        elif scope_parts:
            qualified_name = ".".join([*scope_parts, name])
        else:
            qualified_name = name
        if kind == "function" and class_scope_depth > 0:
            kind = "method"
    else:
        if parent_symbol:
            qualified_name = f"{parent_symbol.qualified_name}.{name}"
            # A function is a method only when its immediate lexical parent is a
            # type/class container (spec.container_node_types), not another
            # function. Nested/closure functions stay kind='function' (audit V7).
            if kind == "function" and parent_is_container:
                kind = "method"
        else:
            qualified_name = name

    signature_node = node
    if language in ("cpp", "arduino"):
        wrapper = _nearest_cpp_template_wrapper(node)
        if wrapper:
            signature_node = wrapper
    elif language == "go":
        signature_node = _go_binding_span_node(node)

    # Build signature
    signature = _build_signature(signature_node, spec, source_bytes)

    # Extract docstring
    docstring = _extract_docstring(signature_node, spec, source_bytes)

    # Extract decorators
    decorators = _extract_decorators(node, spec, source_bytes)

    start_node = signature_node
    # Dart: function_signature/method_signature have their body as a next sibling
    end_byte = node.end_byte
    end_line_num = node.end_point[0] + 1
    # ⚠⚠ **A WIDENED START NEEDS THE WIDENED END** (#817, found in review).
    # `_go_binding_span_node` moves the start out to the declaration; leaving the
    # end on the spec recorded `type (\n\tA int` for a one-name grouped block
    # -- bytes that do not close, a `content_hash` over a fragment, and an
    # `end_line` disagreeing with the `signature` beside it, which is built
    # from the span node. The two halves of one span must come from one node.
    #
    # ⚠ #817 scoped this to Go and left the C++ template wrapper, which shares
    # this variable, for its own decision. #827 made it on its own measurement:
    # the wrapper's end differs from the item's ONLY for a templated class or
    # struct, whose `;` belongs to the `template_declaration`, and that span
    # was the fragment shape this comment describes. One rule for both
    # languages now; what moved is named in the CHANGELOG and under
    # `PARSER_GENERATION`.
    if signature_node is not node:
        end_byte = signature_node.end_byte
        end_line_num = signature_node.end_point[0] + 1
    if node.type in ("function_signature", "method_signature"):
        next_sib = node.next_named_sibling
        if next_sib and next_sib.type == "function_body":
            end_byte = next_sib.end_byte
            end_line_num = next_sib.end_point[0] + 1

    # Compute content hash
    symbol_bytes = source_bytes[start_node.start_byte:end_byte]
    c_hash = compute_content_hash(symbol_bytes)

    # Detect interface / trait / abstract keywords for dispatch resolution
    iface_keywords = _detect_interface_keywords(node, language)

    # Create symbol
    symbol = Symbol(
        id=make_symbol_id(filename, qualified_name, kind),
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        signature=signature,
        docstring=docstring,
        decorators=decorators,
        keywords=iface_keywords,
        parent=parent_symbol.id if parent_symbol else None,
        line=start_node.start_point[0] + 1,
        end_line=end_line_num,
        byte_offset=start_node.start_byte,
        byte_length=end_byte - start_node.start_byte,
        content_hash=c_hash,
    )

    return symbol


def kotlin_property_name(node, source_bytes: bytes) -> Optional[str]:
    """The identifier a Kotlin `property_declaration` binds, or None.

    The grammar puts it under `variable_declaration > simple_identifier`, two
    levels down, which is why `name_fields` cannot express it and
    `KOTLIN_SPEC` resolves it through `_extract_name` instead (#732).

    ⚠ Returns None for a destructuring declaration (`val (a, b) = pair`), which
    the grammar spells `multi_variable_declaration` and which binds more than
    one name. That form is still unindexed and is in #724's inventory; naming
    it here would have to pick one of its names, which is worse than nothing.
    """
    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "variable_declaration":
            for sub in child.children:
                parse_budget.checkpoint()
                if sub.type == "simple_identifier":
                    return source_bytes[sub.start_byte:sub.end_byte].decode("utf-8")
            return None
    return None


#: The node types a Kotlin `property_declaration` sits DIRECTLY under when it
#: declares a member of a type or a file-scope property. Anything else is a
#: local variable.
_KOTLIN_MEMBER_PARENTS = frozenset({
    "class_body",       # class, interface, object, companion object, object literal
    "enum_class_body",  # an enum class spells its body differently
    "source_file",      # a top-level `val`/`var`
})


def kotlin_property_is_local(node) -> bool:
    """Is this Kotlin `property_declaration` a LOCAL VARIABLE? (#732)

    ⚠⚠ Kotlin's grammar spells a local `val x = 1` inside a function with the
    SAME node type as a class member, so declaring `property_declaration`
    without this gate indexed every local variable in every Kotlin file --
    including one declared in a `for` body -- as a `property`. Measured before
    the gate: `Foo.m.localOrdinary`, `Foo.m.inner` and `topFn.topLocal` were
    all symbols. That widening moves symbol counts in every index and every
    published dead-code grade, which is the blast radius the comment beside
    `_CLASS_SCOPED_CONSTANT_LANGUAGES` declines to take for other languages.

    ⚠⚠ **An ALLOWLIST of member parents, and the first version was a denylist
    of local scopes -- which was wrong for three shapes and shipped past its
    own tests.** `{function_body, lambda_literal, anonymous_initializer}` with
    an ancestor walk missed a secondary constructor's body, an `if`/`when`
    expression body, and therefore a local inside a class-scope initialiser:
    `class C { constructor() { val inCtor = 2 } }` published `inCtor` as a
    property of `C`. That is [[a-guard-written-against-a-spelling]] recurring
    through its own fix, in the commit written to close it. **Asked the
    grammar instead of guessing**, over 25 shapes (members, secondary
    constructors, `init`, getter and setter bodies, `try`, `while`, `for`,
    `when`, lambdas, expression-bodied functions): every local's direct parent
    is `statements`, and every member's is one of the three above. No walk is
    needed and the exceptions are zero.

    ⚠ The direction matters. An allowlist fails CLOSED -- a container spelling
    this set does not know yields no symbol, which is the pre-#732 status quo
    -- where a denylist fails OPEN and publishes a local as class state. A
    missed member is a gap; a false member moves a published grade.

    ⚠ Reads the DIRECT parent rather than walking, because a walk cannot tell
    a member of a local class (`class_body` under `statements`, a real member
    of an indexed type) from a local beside it.
    """
    parent = node.parent
    return parent is None or parent.type not in _KOTLIN_MEMBER_PARENTS


def kotlin_file_scope_binding_kind(node, source_bytes: bytes) -> Optional[str]:
    """The kind of a FILE-SCOPE Kotlin property, or None for a member (#807).

    ⚠⚠ Kotlin published `val topLevel = 1` and `var topVar = 2` as `property`,
    the word `KIND_ORDER` reserves for class state, with `parent=None`. The
    ruling is the one Swift and Scala already carry at module scope, with JS
    `const`/`let` and Go `const`/`var` beside them: `var` is a `variable`; a
    `val` with no accessor and no delegate is a `constant` (its value is its
    initializer, or for a declaration-only `expect val` whatever the `actual`
    supplies); a `val` whose READ runs code -- a getter, which every extension
    property has, or a delegate -- is a `variable`, because its value can
    differ between reads (Swift's top-level computed `var` reads the same).

    ⚠ The CONSTANT channel still decides first and this never overrides it:
    `const val` and a SCREAMING_CASE `val` (#428, #732) are `constant` at file
    scope even with a getter or delegate (`val LOG by lazy { ... }`), because
    `kotlin_property_is_constant` reads the name as the author's declaration.
    In a class body that name rule is the whole answer, since Kotlin uses
    `val` for ordinary properties.

    ⚠⚠ **Scope is the node's DIRECT parent, never `parent_is_container`.** An
    object literal's members (`fun f() = object : R { val a = 1 }`) have a
    function or a property as their parent SYMBOL and are still members; a
    rule keyed on the missing container would call them constants.

    ⚠⚠ At file scope tree-sitter-kotlin SPILLS an accessor or delegate written
    on its own line into a SIBLING: a `getter` node; an `assignment` or
    `call_expression` starting `get(` when the getter's body holds an object
    literal (`val g: Any\\n  get() = object { ... }`, which it error-recovers);
    a `prefix_expression(annotation, get(...))` for an annotated block-bodied
    one; and an expression starting `by` (`val vm: VM\\n    by viewModels()`).
    Its annotations may also spill as `annotation` siblings ahead of it. So
    the sibling is read by its FIRST TOKEN as well as by its type, skipping
    comments and annotations (`_KOTLIN_SPILL_SKIP`) at every level.

    ⚠⚠ The two token halves are gated DIFFERENTLY, because Kotlin's grammar
    is: a getter binds after an initializer AND after an optional `;`
    (`(NL* ';')? NL* getter`), so `get(` counts in both cases; a delegate
    cannot follow an initializer or a `;`, so `by` counts only for a `val`
    with no initializer and no `;` in the gap (the grammar keeps `;` as no
    node, so it is read from the gap bytes, comments and annotations
    excluded).

    ⚠ A getter with NO BODY (`val a = 1 get`, `@JvmName("x") get`) is the
    default accessor: no code runs on read, so it does not count, and on the
    token path a `get` whose next TOKEN is not `(` is an ordinary expression.
    Newlines and comments between `get` and `(` are whitespace to Kotlin
    (`'get' {NL} '('`), so the next token is read from the tree.

    ⚠ Not handled, recorded: Kotlin 2.x's experimental explicit backing field
    (`val x: Int\\n  field = 1\\n  get() = field + 1`, opt-in via
    `-Xexplicit-backing-fields`) spills `field` first, so its getter is not
    reached and the `val` reads `constant`.
    """
    if node.parent is None or node.parent.type != "source_file":
        return None
    is_val = False
    has_initializer = False
    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "binding_pattern_kind":
            is_val = source_bytes[child.start_byte:child.end_byte] == b"val"
        elif child.type in ("property_delegate", "receiver_type"):
            return "variable"
        elif child.type == "getter" and _kotlin_getter_has_body(child):
            return "variable"
        elif child.type == "=":
            has_initializer = True
    if not is_val:
        return "variable"
    gap = bytearray()
    cursor = node.end_byte
    following = node.next_named_sibling
    # Comments, and the annotations of a spilled accessor, which the grammar
    # spills as siblings of their own ahead of it (`@JvmName("k") get() = ...`).
    while following is not None and following.type in _KOTLIN_SPILL_SKIP:
        parse_budget.checkpoint()
        gap += source_bytes[cursor:following.start_byte]
        cursor = following.end_byte
        following = following.next_named_sibling
    if following is None:
        return "constant"
    if following.type == "getter":
        return "variable" if _kotlin_getter_has_body(following) else "constant"
    gap += source_bytes[cursor:following.start_byte]
    first = _kotlin_first_token(following)
    token = source_bytes[first.start_byte:first.end_byte]
    if token == b"get":
        # Kotlin's grammar is `'get' {NL} '('` with comments as whitespace, so
        # the next TOKEN is read from the tree, never the next byte.
        after = _kotlin_next_leaf(first)
        called = after is not None and source_bytes[after.start_byte:after.end_byte] == b"("
        return "variable" if called else "constant"
    if token == b"by" and not has_initializer and b";" not in gap:
        return "variable"
    return "constant"


#: Nodes between a file-scope Kotlin property and its spilled accessor that
#: are not the accessor: comments, and the annotations the grammar spills
#: ahead of it (as siblings, or as the first child of a `prefix_expression`).
_KOTLIN_SPILL_SKIP = frozenset({"line_comment", "multiline_comment", "annotation"})


def _kotlin_first_token(node):
    """The first token of `node` NOT inside an annotation or comment: a
    block-bodied getter with an annotation spills as
    `prefix_expression(annotation, get(...))` (#807)."""
    first = node
    while first.child_count:
        parse_budget.checkpoint()
        first = next(
            (c for c in first.children if c.type not in _KOTLIN_SPILL_SKIP),
            first.children[0],
        )
        if first.type in _KOTLIN_SPILL_SKIP:
            break
    return first


def _kotlin_is_spilled_accessor(node, source_bytes: bytes) -> bool:
    """Is `node` a Kotlin accessor the grammar spilled out of the property
    declaration before it (#858)? A `getter`/`setter` node, or the
    error-recovered form whose first token is `get`/`set` followed by `(`
    (#807's reading, one question shared)."""
    if node.type in ("getter", "setter"):
        return True
    # Cheap reject before the token walk: the spill starts at `get`/`set` or
    # at an annotation ahead of it, and this runs after every property.
    if not _KOTLIN_ACCESSOR_START.match(source_bytes, node.start_byte):
        return False
    first = _kotlin_first_token(node)
    if source_bytes[first.start_byte:first.end_byte] not in (b"get", b"set"):
        return False
    after = _kotlin_next_leaf(first)
    return after is not None and source_bytes[after.start_byte:after.end_byte] == b"("


_KOTLIN_BY = re.compile(rb"by\b")
_KOTLIN_ACCESSOR_START = re.compile(rb"get\b|set\b|@")
_KOTLIN_SPILL_START = re.compile(rb"get\b|set\b|by\b|@")
#: The nodes whose children can be a property with a spilled accessor: a file
#: and a class, object or enum body. A local `val` cannot have an accessor.
_KOTLIN_PROPERTY_PARENTS = frozenset({"source_file", "class_body", "enum_class_body"})


def _kotlin_gap(source_bytes: bytes, start: int, skipped: list, end: int) -> bytes:
    """The bytes between `start` and `end` outside the `skipped` nodes (#807's
    gap: a `;` there forbids a delegate; comments and annotations are not it)."""
    gap = bytearray()
    cursor = start
    for node in skipped:
        parse_budget.checkpoint()
        gap += source_bytes[cursor:node.start_byte]
        cursor = node.end_byte
    gap += source_bytes[cursor:end]
    return bytes(gap)


def _kotlin_adopted_accessors(children, source_bytes: bytes) -> dict:
    """`{property node id: (nodes...)}` for every Kotlin property among `children`
    whose accessors the grammar spilled into following SIBLINGS (#858).

    ⚠⚠ A getter or setter on its own line is a sibling of the property, so
    everything declared in its body (an object literal's members, a local
    function) was walked with the ENCLOSING owner: no owner at file scope,
    the class at class scope (`C.gg`, and an object literal's `fun` promoted
    to a method of the class). Walked as the property's own children instead,
    the same line split answers exactly what the one-line form answers, owner
    and span alike. Comments and annotations between them go with the
    accessor they precede; with no accessor after them nothing is adopted.

    ⚠ A `by` delegate on its own line spills the same way
    (`val vm: VM / by lazy { object { ... } }`) and is adopted under #807's
    gate: a delegate cannot follow an initializer or a `;`, so only a
    property with neither takes one, and nothing follows it (review round 1).
    """
    adopted: dict = {}
    for index, child in enumerate(children):
        parse_budget.checkpoint()
        if child.type != "property_declaration":
            continue
        taken: list = []
        pending: list = []
        for position in range(index + 1, len(children)):
            parse_budget.checkpoint()
            following = children[position]
            if not following.is_named:
                break
            if following.type in _KOTLIN_SPILL_SKIP:
                pending.append(following)
                continue
            # One byte match settles the ordinary case (this runs after every
            # property): a spill starts at `get`, `set`, `by` or an annotation.
            if following.type not in ("getter", "setter") and not _KOTLIN_SPILL_START.match(
                source_bytes, following.start_byte
            ):
                break
            # Read from the sibling's own BYTES: in a class body the grammar
            # error-recovers the delegate into an `ERROR` that keeps no token
            # for `by lazy`, so a first-token read cannot see it. The gate is
            # checked only then (this runs after every property).
            if (
                not taken
                and _KOTLIN_BY.match(source_bytes, following.start_byte)
                and not any(c.type in ("=", "property_delegate") for c in child.children)
                and b";" not in _kotlin_gap(source_bytes, child.end_byte, pending, following.start_byte)
            ):
                taken.extend(pending)
                taken.append(following)
                break
            if not _kotlin_is_spilled_accessor(following, source_bytes):
                break
            taken.extend(pending)
            taken.append(following)
            pending = []
        if taken:
            adopted[child.id] = tuple(taken)
    return adopted


def _kotlin_cover_adopted(symbols: list, start: int, node, last, source_bytes: bytes) -> None:
    """Extend the symbol a Kotlin property just emitted (at `symbols[start:]`,
    spanning exactly `node`) over its adopted accessors, as the one-line form
    spans them (#858)."""
    for index in range(start, len(symbols)):
        parse_budget.checkpoint()
        symbol = symbols[index]
        if symbol.byte_offset == node.start_byte and symbol.byte_length == node.end_byte - node.start_byte:
            symbols[index] = dataclasses.replace(
                symbol,
                end_line=last.end_point[0] + 1,
                byte_length=last.end_byte - node.start_byte,
                content_hash=compute_content_hash(source_bytes[node.start_byte:last.end_byte]),
            )
            return


def _kotlin_next_leaf(node):
    """The leaf after `node` in document order, skipping comments, or None."""
    current = node
    while current is not None:
        parse_budget.checkpoint()
        sibling = current.next_sibling
        while sibling is not None and sibling.type in ("line_comment", "multiline_comment"):
            parse_budget.checkpoint()
            sibling = sibling.next_sibling
        if sibling is not None:
            while sibling.child_count:
                parse_budget.checkpoint()
                sibling = sibling.children[0]
            if sibling.type in ("line_comment", "multiline_comment"):
                current = sibling
                continue
            return sibling
        current = current.parent
    return None


def _kotlin_getter_has_body(getter) -> bool:
    """Does this Kotlin `getter` run code on read? A bodiless `get` is the
    default accessor and returns the backing field (#807 review)."""
    return any(child.type == "function_body" for child in getter.children)


def kotlin_property_is_constant(node, source_bytes: bytes) -> bool:
    """Does this Kotlin property belong to the CONSTANT channel? (#428, #732)

    ⚠⚠ THE ONE ANSWER, asked by both channels. `property_declaration` sits in
    `KOTLIN_SPEC.constant_patterns` AND in its `symbol_node_types`, and
    `_walk_tree` runs the constant check independently of symbol extraction on
    the same node rather than as an `elif`. Two channels deciding separately
    emit `const val MAX` twice -- once as a constant, once as a property. This
    predicate is what makes the split DISJOINT: the constant branch extracts
    when it answers True and `_extract_name` declines when it does.

    ⚠⚠ Disjoint is not exhaustive, and the difference cost a real hole.
    The constant channel is ALSO gated on scope (`parent_symbol is None`
    unless the language is in `_CLASS_SCOPED_CONSTANT_LANGUAGES`), and a
    decline here carries no scope information, so it cannot know whether
    the other channel will accept. Kotlin had to join that set in the same
    change; before it did, `val MAX_SIZE` in a class body and `const val`
    in a companion object were emitted by NEITHER channel. Found in review.

    The rule is #428's, unchanged and moved rather than rewritten: a `const
    val` is a constant by declaration, and a plain `val` is merely immutable --
    Kotlin uses `val` for ordinary properties -- so it also counts as a
    constant when its NAME reads as one, the convention the other extractors
    use. A `var` is never a constant.
    """
    is_const = False
    is_val = False
    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "modifiers":
            for mod in child.children:
                parse_budget.checkpoint()
                if source_bytes[mod.start_byte:mod.end_byte] == b"const":
                    is_const = True
        elif child.type == "binding_pattern_kind":
            if source_bytes[child.start_byte:child.end_byte] == b"val":
                is_val = True
    if not is_val:
        return False
    if is_const:
        return True

    name = kotlin_property_name(node, source_bytes)
    if name is None:
        return False
    return name.isupper() or (len(name) > 1 and name[0].isupper() and "_" in name)


def _csharp_member_kind(node, source_bytes: bytes) -> Optional[str]:
    """Only a `const` field is a constant in C# (#770).

    ⚠⚠ **A NARROWING, and the spec states the rest.** `CSHARP_SPEC` declares
    `field_declaration` a `field`, `property_declaration` a `property` and the
    two event forms likewise, because that is what the member IS.
    `tests/test_declared_forms_extract.py` asserts that what a spec advertises
    is what the product emits, so a predicate that contradicted the map would
    fail there -- correctly. This only removes the one case the map cannot see.

    ⚠ `static readonly` is deliberately NOT a constant. Java's rule needs both
    `static` and `final` because Java has no other way to spell one; C# has
    `const`, so `readonly` is the keyword chosen when you do not mean it.

    ⚠ A `modifier` node wraps its keyword as a typed CHILD (`const`, `readonly`,
    `static`), so the test is on the grandchild's type, not on the modifier's
    text. Reading the text would work until someone writes a comment between.
    """
    if node.type == "field_declaration" and has_modifier_keyword(node, "const"):
        return "constant"
    return None


def has_modifier_keyword(node, keyword: str) -> bool:
    """Does this declaration carry `keyword` as a modifier?

    ⚠⚠ **Two grammar shapes, one question, and that is why this is shared.**
    C# hangs `modifier` nodes directly off the declaration; Apex wraps them in
    a `modifiers` node first. Writing the Apex answer as a second function is
    the 08-19 standing lesson exactly -- a second derivation of a settled rule
    -- and `java_field_is_constant`'s docstring already says what happens next.

    ⚠ A `modifier` node wraps its keyword as a typed CHILD (`const`, `final`,
    `static`), so the test is on the grandchild's type, not on the modifier's
    text. Reading the text would work until someone writes a comment between.

    ⚠ Public because `_parse_apex_symbols` is a CUSTOM parser and cannot reach
    `_STATE_KIND_REFINERS`; `solidity_state_variable_kind` is the same shape.
    """
    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "modifier":
            if any(g.type == keyword for g in child.children):
                return True
        elif child.type == "modifiers":
            if any(
                m.type == "modifier" and any(g.type == keyword for g in m.children)
                for m in child.children
            ):
                return True
    return False


def dlang_variable_kind(node) -> Optional[str]:
    """What a D `variable_declaration` declares (#776).

    ⚠⚠ **`immutable` IS a constant here, the opposite of Solidity's ruling, and
    the discriminator is the PAIR each language offers.** Solidity spells a
    real constant `constant`, so its `immutable` is the keyword you choose when
    you do not mean one and `solidity_state_variable_kind` returns `field` for
    it. D has no such pair: `immutable` is a true immutability guarantee and
    the nearest alternative, a manifest `enum`, is a different declaration form
    rather than a competing modifier. `const` is the same guarantee through a
    different qualifier and gets the same answer.

    ⚠ The qualifier is a `type_ctor` inside the `type` node, not a modifier, so
    this cannot use `has_modifier_keyword` -- D spells it as part of the type.
    """
    if node.type != "variable_declaration":
        return None
    for child in node.children:
        parse_budget.checkpoint()
        if child.type != "type":
            continue
        for g in child.children:
            parse_budget.checkpoint()
            if g.type == "type_ctor" and any(
                k.type in ("immutable", "const") for k in g.children
            ):
                return "constant"
    return "field"


def apex_member_kind(node) -> Optional[str]:
    """What an Apex `field_declaration` declares (#774).

    ⚠⚠ **`static final` is a `constant` here, and that is the OPPOSITE of the
    C# ruling one function up.** `java_field_is_constant` requires both because
    Java has no other way to spell a constant, and Apex is the same shape: it
    has no `const`. C# does, which is why `static readonly` is a `field` there
    -- `readonly` is the keyword you choose when you specifically do not mean a
    constant, and Apex offers no such choice.

    ⚠ A PROPERTY is the same node carrying an `accessor_list`
    (`public Integer View { get; set; }`) -- the Apex grammar's spelling of
    C#'s property, which C# gives its own node type. The channel is not the
    kind (#743), so the accessor list is checked before the modifiers.
    """
    if node.type != "field_declaration":
        return None
    if any(c.type == "accessor_list" for c in node.children):
        return "property"
    if has_modifier_keyword(node, "static") and has_modifier_keyword(node, "final"):
        return "constant"
    return "field"


def _swift_member_kind(node, source_bytes: bytes) -> Optional[str]:
    """Only a `let` is a constant in Swift (#769).

    ⚠⚠ A NARROWING, like the C# one: `SWIFT_SPEC` declares both property forms
    `property`, which is Swift's own word for a class member (stored or
    computed) and what Kotlin's `var` already carries (#732). This removes the
    `let` case, which the map cannot see because `let` and `var` share one node.

    ⚠ A protocol requirement with no binder is left to the spec's `property`:
    a requirement is never a constant, so there is nothing to narrow.
    """
    if node.type not in ("property_declaration", "protocol_property_declaration"):
        return None
    binding = next(
        (c for c in node.children if c.type == "value_binding_pattern"), None
    )
    if binding is None:
        return None
    return "constant" if any(g.type == "let" for g in binding.children) else None


def solidity_state_variable_kind(node) -> Optional[str]:
    """A contract's state variable is a member, and only `constant` is one (#788).

    ⚠⚠ Public because `_parse_solidity_symbols` is a CUSTOM parser and does not
    go through `_extract_symbol`, so the registry below cannot reach it. It asks
    this same function rather than carrying its own copy of the rule -- the #732
    lesson that a second transcription drifts.

    ⚠ `immutable` is a `field`, for the reason C# `readonly` is: Solidity has a
    dedicated `constant` keyword, so `immutable` is the one you choose when you
    do not mean it. The grammar spells `constant` as an ANONYMOUS child and
    `immutable` as a named one, which is why this tests types and not `is_named`.
    """
    if node.type != "state_variable_declaration":
        return None
    return "constant" if any(c.type == "constant" for c in node.children) else "field"


#: The node types a Go `type_declaration` uses to bind ONE name.
#:
#: ⚠ `type_alias` is here although no spec maps it and it yields no symbol: it
#: is counted to decide whether the declaration binds one name, and
#: `type ( A = int; B int )` binds two. Counting only `type_spec` there would
#: hand `B` a span covering `A`'s line as well.
_GO_TYPE_BINDING_NODE_TYPES = frozenset({"type_spec", "type_alias"})


#: Every Go spec that binds a package-level name, with the declaration that
#: holds it and the function that lists the specs a declaration holds (#826).
_GO_BINDING_SPECS: dict[str, tuple[str, Callable]] = {}


def _go_binding_span_node(node):
    """The widest node that addresses this Go binding's name ALONE (#817, #826).

    The declaration when it holds one spec -- `type S struct{...}`,
    `const S = 3`, `var T = 4`, keyword included, which is what a reader opens
    and what every existing index already records -- and the spec itself when
    the declaration holds several (a grouped `( ... )` block).

    ⚠⚠ **Uniqueness is the requirement, not tidiness.** #778's receiver pass
    joins a method to its owner by BYTE OFFSET, so three grouped types sharing
    the declaration's span would collapse to one entry and leave two of them
    unable to own anything. #817 fixed that for `type` alone; the `var` and
    `const` channels kept giving every name in a grouped block the block's
    span on the claim that no narrower node existed, which Go's grammar
    refutes: a `const_spec` and a `var_spec` per line (#826). One rule, asked
    here by all four spec types, so the two channels cannot answer differently
    again.

    ⚠ A spec that itself binds several names (`const D, E = 5, 6`) is the
    narrowest node addressing either name, so both record it: the rule, not
    an exception, and never a synthesised range (#414).

    ⚠ The narrowest such node is the spec in BOTH spellings, and taking it
    uniformly is the simpler rule -- it was rejected because it moves the
    offset of every single-spec Go symbol in every index and drops the keyword
    from every signature, to fix a form that is the minority of them.

    ⚠ Returns the node unchanged for anything that is not a binding spec, so
    every other Go symbol keeps the node it had.
    """
    entry = _GO_BINDING_SPECS.get(node.type)
    if entry is None:
        return node
    decl_type, specs_of = entry
    decl = node.parent
    if decl is None or decl.type != decl_type:
        return node
    return decl if sum(1 for _ in specs_of(decl)) == 1 else node


def _go_type_spec_nodes(decl):
    return (c for c in decl.children if c.type in _GO_TYPE_BINDING_NODE_TYPES)


def _go_const_spec_nodes(decl):
    return (c for c in decl.children if c.type == "const_spec")


def _go_receiver_type_name(method_node, source: "ByteSlicedSource") -> Optional[str]:
    """The NAME of the type a Go method hangs off, or None (#778).

    The receiver is the method's FIRST `parameter_list`, and its type sits at
    one of three depths: `(i ID)` is a bare `type_identifier`, `(a *Audit)`
    wraps it in `pointer_type`, and `(b *Box[T])` wraps that in `generic_type`.
    The first `type_identifier` in a depth-first walk is the base type in all
    three -- the receiver's own variable is an `identifier`, a different node
    type, so it cannot be mistaken for one.
    """
    receiver = next(
        (c for c in method_node.children if c.type == "parameter_list"), None
    )
    if receiver is None:
        return None
    stack = list(receiver.children)
    while stack:
        parse_budget.checkpoint()
        node = stack.pop(0)
        if node.type == "type_identifier":
            return source[node.start_byte:node.end_byte]
        stack = list(node.children) + stack
    return None


def _go_field_names(field_node, source: "ByteSlicedSource") -> list[str]:
    """Every member name one Go `field_declaration` declares.

    `X, Y int` carries TWO `field_identifier` children and is two members --
    reading one indexes half a line. An EMBEDDED field carries NONE: the
    grammar gives only the type, and Go's own selector for it is the type's
    base name (`a.Reader` for an embedded `io.Reader`), so that is the name it
    takes. Skipping it would report a struct as having fewer members than it
    has.
    """
    named = [
        source[c.start_byte:c.end_byte]
        for c in field_node.children
        if c.type == "field_identifier"
    ]
    if named:
        return named
    embedded = [c for c in field_node.children if c.type != "field_identifier"]
    while embedded:
        parse_budget.checkpoint()
        node = embedded.pop(0)
        if node.type == "type_identifier":
            return [source[node.start_byte:node.end_byte]]
        embedded = list(node.children) + embedded
    return []


def _attach_go_receivers_and_fields(
    root_node, symbols: list[Symbol], source_bytes: bytes, filename: str
) -> None:
    """Give a Go method its receiver and a Go struct its fields (#778).

    ⚠⚠ **A SECOND PASS, and that is forced by the language.** Go does not
    require a type to be declared before a method on it, so a walk that
    resolved a receiver as it met one would answer `unknown` for every method
    that came first -- and would look correct on any fixture written in the
    other order. This runs against the types the walk already found.

    ⚠⚠ **Ids MOVE for every Go method**: `make_symbol_id` is keyed on the
    qualified name, and `RunIt` becomes `Audit.RunIt`. Go is the only language
    in this family that pays that, because the other five were already
    qualified and only lacked `parent`.

    ⚠⚠ **Scope is what makes a Go type name an identity, and only a
    package-level type can carry a method.** A `type` inside a function body
    is a DIFFERENT type that happens to share a name, so an owner table keyed
    on the bare name let a function-local `type Config` take the package-level
    `Config`'s method AND its fields: the method got a wrong owner, a wrong
    qualified name and a wrong id, the local type gained a field it does not
    declare, and the real type was left reporting zero members -- the very
    symptom #778 exists to fix. **That is fabrication where the pre-#778
    answer was an honest absence.** Both loops below read `root_node.children`
    and never enter a body.

    ⚠⚠ **A LINE IS NOT AN IDENTITY EITHER.** Keying methods on `start_point`
    collapsed two declarations beginning on one line -- `func (a A) X() {};
    func (a A) Y() {}` resolved `Y` and left `X` bare, because the second write
    to the dict won. gofmt splits that line, which is why such a bug survives
    review and surfaces in the one file nobody formatted. Both joins are on the
    declaration node's START BYTE, which is what the spec walk records as a
    symbol's `byte_offset`; if that ever stops holding, the lookup misses and
    the member keeps today's answer, which is the safe direction.

    ⚠ A receiver whose type is not in THIS file keeps today's answer. Go allows
    the type to live in another file of the package, this parser sees one file,
    and inventing an owner id would be worse than leaving the method
    unqualified -- absence over fabrication.

    ⚠ A struct nested anonymously inside a field (`Inner struct { Deep int }`)
    contributes `Inner` and not `Deep`: only the outer `field_declaration_list`
    is read. That under-reports in the same direction the pre-#778 tree did and
    is pinned as a limit, not a claim.
    """
    source = ByteSlicedSource(source_bytes)
    type_at = {s.byte_offset: s for s in symbols if s.kind == "type"}
    method_at = {s.byte_offset: s for s in symbols if s.kind == "method"}
    if not type_at:
        return

    # PACKAGE-LEVEL specs only, so a function-local type of the same name is
    # never a candidate owner.
    types_by_name: dict[str, Symbol] = {}
    spec_owners: list[tuple[object, Symbol]] = []
    for decl in root_node.children:
        parse_budget.checkpoint()
        if decl.type != "type_declaration":
            continue
        for spec in decl.children:
            parse_budget.checkpoint()
            if spec.type != "type_spec":
                continue
            # ⚠⚠ **The join asks `_go_binding_span_node`, which is the same
            # function the walk used to record the offset** -- not a second
            # copy of the rule that would drift from it (08-19). Every spec in
            # a grouped block resolves to its OWN symbol since #817; before
            # that, a declaration yielded one symbol and this loop needed a
            # name check to stop the second spec handing its fields to the
            # first (retired, `harness/retired.json`).
            owner = type_at.get(_go_binding_span_node(spec).start_byte)
            if owner is None:
                continue
            # ⚠ The owner's NAME comes off the symbol rather than being read
            # back out of the spec: `type ID int` carries two
            # `type_identifier` children and the second is what it is defined
            # AS, so re-deriving it here was a second chance to pick the wrong
            # one.
            types_by_name.setdefault(owner.name, owner)
            spec_owners.append((spec, owner))
    if not types_by_name:
        return

    # A Go method is only ever declared at package scope, so this does not
    # descend either.
    for node in root_node.children:
        parse_budget.checkpoint()
        if node.type != "method_declaration":
            continue
        owner = types_by_name.get(_go_receiver_type_name(node, source) or "")
        method = method_at.get(node.start_byte)
        if owner is None or method is None:
            continue
        qualified, owner_id = _member_of(owner, method.name)
        method.qualified_name = qualified
        method.parent = owner_id
        method.id = make_symbol_id(filename, qualified, method.kind)

    for node, owner in spec_owners:
        parse_budget.checkpoint()
        struct = next((c for c in node.children if c.type == "struct_type"), None)
        if struct is None:
            continue
        for field_list in struct.children:
            parse_budget.checkpoint()
            if field_list.type != "field_declaration_list":
                continue
            for field in field_list.children:
                parse_budget.checkpoint()
                if field.type != "field_declaration":
                    continue
                for name in _go_field_names(field, source):
                    parse_budget.checkpoint()
                    qualified, owner_id = _member_of(owner, name)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, qualified, "field"),
                        file=filename, name=name, qualified_name=qualified,
                        kind="field", language="go",
                        signature=source[field.start_byte:field.end_byte].strip()[:120],
                        docstring="",
                        line=field.start_point[0] + 1,
                        end_line=field.end_point[0] + 1,
                        byte_offset=field.start_byte,
                        byte_length=field.end_byte - field.start_byte,
                        content_hash=compute_content_hash(
                            source_bytes[field.start_byte:field.end_byte]
                        ),
                        parent=owner_id,
                    ))


def _member_of(parent: Optional[Symbol], name: str) -> tuple[str, Optional[str]]:
    """The qualified name and owner id for a member of `parent` (#788).

    ⚠⚠ **ONE function, asked by five custom parsers, and that is the point.**
    Apex, D, Groovy, Objective-C and Solidity each threaded the enclosing
    class's NAME down their own walk and rebuilt `f"{scope}.{name}"` by hand,
    so every one of them qualified its members correctly and left `parent` at
    None -- invisible to the file summary's member count (#760), to
    `get_file_outline`'s tree, and to every other parent-keyed reader. The
    owner's id was already computed one frame up and thrown away.

    ⚠ This named `get_class_hierarchy` until #821 measured it: that tool does
    not read `parent` at all, it builds from `_parse_bases(signature)`. The
    only reader of `build_symbol_tree` under `src/` is `get_file_outline`.

    ⚠ The qualified name is deliberately byte-identical to what those five
    parsers already emitted, because `make_symbol_id` is keyed on it: this
    populates `parent` and moves no id.
    `test_the_qualified_name_does_not_move` is the witness.

    ⚠ `None` in, bare name out. A free function belongs to nothing, and
    inventing an owner for it is the error #780/#783 kept out of the constant
    channel.
    """
    if parent is None:
        return name, None
    owner = parent.qualified_name or parent.name
    return f"{owner}.{name}", parent.id


#: language -> (node, source_bytes) -> kind, consulted by `_extract_symbol`
#: whenever `symbol_node_types` maps a node to a STATE kind.
#:
#: ⚠⚠ ONE registry, not N free functions, and that is the point. Four
#: per-language mutability predicates already existed
#: (`kotlin_property_is_constant`, `java_field_is_constant`,
#: `js_binding_is_constant`, `_python_name_is_constant`), each reached from its
#: own call site, and #770 is what happens when a fifth language needs the
#: question and nobody sees that it was already asked four times.
#: `java_field_is_constant` says it outright: "the rule must be MOVED rather
#: than copied -- a second transcription works on the day it is written and
#: drifts into a gap or a double-emit later."
#:
#: ⚠ The RULE the four share, stated once: a member is `constant` only when the
#: language's own dedicated constant keyword is used. C# has `const`, so
#: `readonly` is not it; Solidity has `constant`, so `immutable` is not it;
#: Swift has `let` and Scala has `val`. Everything else is the language's word
#: for a member -- `field` where it calls them fields, `property` where it calls
#: them properties (#743's split, which is why this returns three words).
#:
#: ⚠⚠ **Scala is deliberately ABSENT and that is the shape to copy.** It spells
#: `val` and `var` as different NODE TYPES, so `SCALA_SPEC.symbol_node_types`
#: answers on its own and a predicate here would be a second place to look. A
#: language belongs in this table only when one node type carries both meanings.
_STATE_KIND_REFINERS: dict[str, Any] = {
    "csharp": _csharp_member_kind,
    "swift": _swift_member_kind,
}

#: The state kinds that assert MEMBERSHIP of a type. A binding with no container
#: to own it cannot carry one; `variable` is the module-scope word (`KIND_ORDER`).
#:
#: ⚠ `constant` is deliberately absent: a top-level `let`, `val` or `const` is a
#: constant wherever it sits, and demoting it would change what a module-scope
#: immutable has always been indexed as.
_MEMBER_ONLY_STATE_KINDS = frozenset({"field", "property"})

#: Languages whose module-scope binding is demoted out of a member kind.
#:
#: ⚠⚠ **A NAMED SET, not "every language", and Kotlin is the reason.** Kotlin
#: published a top-level `val`/`var` as `property` from #732 to #807, which
#: contradicts `KIND_ORDER`'s own rule -- and demoting it here would be wrong a
#: SECOND way: `variable` is defined there as a module-scope MUTABLE binding,
#: and a Kotlin top-level `val` is immutable without being SCREAMING_CASE, so
#: `kotlin_property_is_constant` has already declined it. Kotlin answers both
#: halves itself instead, through `kotlin_file_scope_binding_kind` (#807).
#:
#: ⚠ Membership is safe for these two BY CONSTRUCTION: their refiner OR SPEC MAP
#: has already turned every immutable module-scope binding into a `constant`, so
#: whatever still carries a member word here is reassignable, which is exactly
#: what `variable` means. **Swift gets that from `_swift_member_kind` and Scala
#: from `SCALA_SPEC.symbol_node_types`** -- Scala has no refiner at all, and an
#: earlier version of this sentence said "their refiners" and would have sent
#: the next author hunting for one. A language added to this set needs that same
#: property checked, by whichever of the two answers for it, plus a row in
#: `tests/test_member_state_is_not_a_constant.py` -- the constant side of each
#: row is what proves the property holds.
_MODULE_SCOPE_VARIABLE_LANGUAGES = frozenset({"swift", "scala"})


def _extract_name(node, spec: LanguageSpec, source_bytes: bytes) -> Optional[str]:
    """Extract the name from an AST node."""
    # Kotlin properties (#732).  The identifier is two levels down, under
    # `variable_declaration > simple_identifier`, so `name_fields` cannot reach
    # it.
    #
    # ⚠⚠ Returning None here is how the CONSTANT channel keeps ownership of a
    # `const val` or a SCREAMING_CASE `val`: `property_declaration` is in both
    # `constant_patterns` and `symbol_node_types`, and an unnamed node is
    # dropped, so declining is what stops the same declaration being emitted
    # twice.  Both sides ask `kotlin_property_is_constant`, so the split cannot
    # drift into a gap or an overlap -- which a second copy of the rule here
    # would eventually do, the [[a-guard-written-against-a-spelling]] shape.
    if spec.ts_language == "kotlin" and node.type == "property_declaration":
        if kotlin_property_is_local(node):
            return None
        if kotlin_property_is_constant(node, source_bytes):
            return None
        return kotlin_property_name(node, source_bytes)

    # Dart: mixin_declaration has identifier as direct child (no field name)
    if node.type == "mixin_declaration":
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "identifier":
                return source_bytes[child.start_byte:child.end_byte].decode("utf-8")
        return None

    # Dart: method_signature wraps function_signature or getter_signature
    if node.type == "method_signature":
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in ("function_signature", "getter_signature"):
                name_node = child.child_by_field_name("name")
                if name_node:
                    return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
        return None

    # Python 3.12+ type alias: `type Name = ...`. The `left` field is a `type`
    # node wrapping the alias name (an identifier, or a generic_type whose first
    # identifier is the name, e.g. `type Vec[T] = ...` -> "Vec"). Descend to the
    # first identifier so both plain and generic aliases resolve.
    if node.type == "type_alias_statement" and spec.ts_language == "python":
        left = node.child_by_field_name("left")
        if left is not None:
            stack = [left]
            while stack:
                parse_budget.checkpoint()
                cur = stack.pop(0)
                if cur.type == "identifier":
                    return source_bytes[cur.start_byte:cur.end_byte].decode("utf-8")
                stack.extend(cur.children)
        return None

    # Dart: type_alias name is the first type_identifier child
    if node.type == "type_alias" and spec.ts_language == "dart":
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "type_identifier":
                return source_bytes[child.start_byte:child.end_byte].decode("utf-8")
        return None

    # Kotlin: no named fields; walk children by type to find name
    if spec.ts_language == "kotlin":
        if node.type in ("class_declaration", "object_declaration", "type_alias"):
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "type_identifier":
                    return source_bytes[child.start_byte:child.end_byte].decode("utf-8")
            return None
        if node.type == "function_declaration":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "simple_identifier":
                    return source_bytes[child.start_byte:child.end_byte].decode("utf-8")
            return None

    # Gleam: type_definition and type_alias names live inside a type_name child
    if spec.ts_language == "gleam" and node.type in ("type_definition", "type_alias"):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "type_name":
                name_node = child.child_by_field_name("name")
                if name_node:
                    return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
        return None

    # C# (#714): three callable members with NO identifier to borrow. Their
    # names are BUILT here rather than pointed at by `name_fields`, which is
    # why they are absent from that map by design.
    #
    # ⚠⚠ The spelling is the whole value. The grammar hands back `+` for an
    # operator; a symbol called `+` matches nothing a reader would type and
    # collides with punctuation in a lexical index. Each name below is what a
    # C# developer writes at the declaration, so searching the declaration's
    # own text finds it.
    if spec.ts_language == "csharp" and node.type == "operator_declaration":
        operator = node.child_by_field_name("operator")
        if operator is not None:
            token = source_bytes[operator.start_byte:operator.end_byte].decode("utf-8")
            # ⚠ C# 11 `operator checked +` is a DIFFERENT member from
            # `operator +` and a type may declare both. The keyword is its own
            # child, not part of the `operator` field, so reading the field
            # alone gave both members the same name -- they stayed id-distinct
            # via `~1`/`~2`, which is exactly the kind of "not a drop, just
            # indistinguishable" that a name-based search cannot recover from.
            checked = any(c.type == "checked" for c in node.children)
            return f"operator checked {token}" if checked else f"operator {token}"
        return None

    if spec.ts_language == "csharp" and node.type == "conversion_operator_declaration":
        # No name field at all. What identifies it is the DIRECTION plus the
        # target type: `explicit` demands a cast at the call site and
        # `implicit` does not, so the two must not collapse to one name.
        target = node.child_by_field_name("type")
        direction = next(
            (c.type for c in node.children if c.type in ("explicit", "implicit")),
            None,
        )
        if target is not None and direction is not None:
            type_name = source_bytes[target.start_byte:target.end_byte].decode("utf-8")
            checked = any(c.type == "checked" for c in node.children)
            keyword = "operator checked" if checked else "operator"
            return f"{direction} {keyword} {type_name}"
        return None

    if spec.ts_language == "csharp" and node.type == "indexer_declaration":
        # Spelled `this[...]`; `this[]` is the form a reader recognises without
        # committing to a parameter list that overloads would disagree about.
        return "this[]"

    # C#: field_declaration and event_field_declaration wrappers
    if spec.ts_language == "csharp" and node.type in ("field_declaration", "event_field_declaration"):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "variable_declaration":
                # Find the first variable_declarator child
                for vdecl in child.children:
                    parse_budget.checkpoint()
                    if vdecl.type == "variable_declarator":
                        name_node = vdecl.child_by_field_name("name")
                        if name_node:
                            return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
        return None

    # Swift (#733): two forms whose `name` field exists and points at the wrong
    # thing, so a `name_fields` entry would be worse than the absence it fixes.
    #
    # ⚠⚠ The grammar spells ONE field name over TWO nestings. A
    # `property_declaration` in a class body carries its `value_binding_pattern`
    # (the `let`/`var`) as a SIBLING of the pattern, so its `name` field is
    # already the bare identifier. A `protocol_property_declaration` carries the
    # keyword INSIDE the pattern, so the identical field reads `var value` -- a
    # name with a space in it, which no reader can type and which cannot be told
    # apart from a fabricated identity (#734's rule for anonymous `given`s).
    #
    # ⚠ Keyed on the PROTOCOL node type, never on "a Swift pattern". A
    # blanket descent would also rewrite `let (a, b) = (1, 2)`, which binds two
    # names and today yields one symbol called `(a, b)`: that is the N-names
    # channel argument from #731/#735 reaching `property_declaration`, a
    # separate defect, and picking `a` there would silently drop `b`.
    if spec.ts_language == "swift" and node.type == "protocol_property_declaration":
        pattern = node.child_by_field_name("name")
        if pattern is not None:
            return _swift_bound_identifier(pattern, source_bytes)
        return None

    if spec.ts_language == "swift" and node.type == "subscript_declaration":
        # No identifier anywhere, and the `name` field is the return type. The
        # name is BUILT -- #714's remedy for the C# indexer, which is the same
        # construct one language over and is spelled `this[]`.
        #
        # ⚠⚠ The BRACKETS ARE LOAD-BEARING and a bare `subscript` is
        # the wrong answer, for a reason outside this module.
        # `tools/_name_reachability.py` decides whether "no references found"
        # is evidence about a symbol, and it asks a property of the STRING: a
        # name that is not a plain identifier cannot be a call-site token in
        # any language, so it refuses the absence claim. A subscript is invoked
        # as `m[i]` and its declaration's name is never written at a call site,
        # so a bare `subscript` -- identifier-shaped, and therefore accepted as
        # searchable -- would hand `check_delete_safe` a confident
        # `safe_to_delete` for a member the corpus uses on every line that
        # indexes the type. That is the defect #714 exists to prevent, walked
        # around by a name that merely LOOKS ordinary.
        #
        # ⚠ A type may declare several subscripts and they share this name.
        # That is #714's accepted limit, taken deliberately: the alternative is
        # committing the name to a parameter list that overloads disagree about.
        # They stay distinct by id and by line.
        return "subscript[]"

    if spec.ts_language == "swift" and node.type == "deinit_declaration":
        # No identifier at all (#754): the grammar's only named child is the
        # body, so `deinit` was declared a method and never emitted. BUILT, as
        # the declaration spells it; a type has at most one, so `Holder.deinit`
        # is unambiguous. ⚠⚠ Unlike `subscript[]` it is identifier-shaped, and
        # Swift forbids CALLING it, so `_name_reachability` refuses an absence
        # claim over it by language -- or `check_delete_safe` would certify the
        # member the runtime calls on every release.
        return "deinit"

    if node.type not in spec.name_fields:
        return None
    
    field_name = spec.name_fields[node.type]
    name_node = node.child_by_field_name(field_name)
    if (
        node.type == "declaration"
        and spec.ts_language in _C_FAMILY_TYPEDEF_LANGUAGES
        and field_name == "declarator"
    ):
        # #850: named by the prototype exactly when the gate took it for one
        # (`_later_prototype`: a variable first, a bare prototype later, a
        # clean parse), so `void (*hp)(int), helper(int);` is `helper`.
        # Otherwise its first, which keeps #755's `int (*gfp)(int);` and never
        # renames a shape only error recovery produces.
        if name_node is not None and _later_prototype(node):
            name_node = _c_family_function_declarator(node) or name_node

    if name_node:
        if spec.ts_language in ("cpp", "arduino"):
            # LEDGER L-54 (jjg, 2026-09-28): a specialisation keeps its
            # arguments, so `hash<A>` and `hash<B>` are two names, not
            # `hash~1`/`~2` in source order.
            if (
                node.type in _C_FAMILY_RECORD_SPECIFIERS
                and name_node.type == "template_type"
                and _cpp_template_type_is_whole(name_node, source_bytes)
            ):
                return _cpp_template_type_name(name_node, source_bytes)
            return _extract_cpp_name(name_node, source_bytes)

        return _c_declarator_name(name_node, source_bytes)

    return None


#: The C declarator wrappers `_c_declarator_name` unwraps. ⚠ `parenthesized_declarator`
#: and `array_declarator` were absent until #823, so `typedef void (*Cb)(int);`
#: was named the literal `(*Cb)` in C while C++'s wider set named it `Cb`.
_C_DECLARATOR_WRAPPERS = frozenset({
    "function_declarator",
    "pointer_declarator",
    "reference_declarator",
    "parenthesized_declarator",
    "array_declarator",
})


def _c_declarator_name(name_node, source_bytes: bytes) -> str:
    """The identifier a C declarator finally binds: a `function_definition`'s
    `declarator` is a `function_declarator` wrapping it, a typedef's may be a
    pointer, array or parenthesized function pointer wrapping it."""
    while name_node.type in _C_DECLARATOR_WRAPPERS:
        # ⚠ `parenthesized_declarator` carries its inner declarator as an
        # UNNAMED child (no `declarator` field), which is why the pre-#823 loop
        # stopped there and named `(*Cb)`.
        parse_budget.checkpoint()
        inner = name_node.child_by_field_name("declarator") or next(
            (c for c in name_node.named_children if c.type in _C_DECLARATOR_WRAPPERS or c.type.endswith("identifier")),
            None,
        )
        if inner:
            name_node = inner
        else:
            break
    return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")


#: The specs whose `type_definition` carries one `declarator` per bound name.
_C_FAMILY_TYPEDEF_LANGUAGES = frozenset({"c", "cpp", "arduino"})


def _extra_declared_names(node, spec: LanguageSpec, source_bytes: bytes, filename: str = "") -> list[str]:
    """Every name a C-family node binds beyond the one its symbol is named by:
    `typedef int A, B;` (#823) and a prototype list `int f(int), g(int);`
    (#852).

    ⚠⚠ `_extract_symbol` returns one symbol per node and `name_fields` reads
    one declarator, so a declaration binding N names yielded one -- #817's
    mechanism one language over, in three spec copies (#698). Each declarator
    goes through the SAME unwrap `_extract_name` uses for the first, so the
    two cannot drift.

    ⚠ In a `declaration` only a declarator that is itself a bare prototype
    binds a function (`int f(int), x;` is `f` alone, as a lone `int x;` emits
    nothing), the one the symbol is already named by is skipped (#850 may name
    it by a later declarator), and a declaration the grammar could not parse
    keeps its old single answer.
    """
    if spec.ts_language not in _C_FAMILY_TYPEDEF_LANGUAGES:
        return []
    if node.type not in ("type_definition", "declaration"):
        return []
    declarators = node.children_by_field_name("declarator")
    if len(declarators) < 2:
        return []
    unwrap = (
        (lambda d: _extract_cpp_name(d, source_bytes))
        if spec.ts_language in ("cpp", "arduino")
        else (lambda d: _c_declarator_name(d, source_bytes))
    )
    if node.type == "type_definition":
        return [n for n in (unwrap(d) for d in declarators[1:]) if n]
    if node.has_error:
        return []
    named = declarators[0]
    if _later_prototype(node):
        named = _c_family_function_declarator(node) or named
    # C has no constructor call, so the ambiguity below is C++'s alone. ⚠ A
    # `.h` may be C++ walked by the C fallback in `_parse_cpp_symbols`, so it
    # keeps the C++ rule whichever grammar won (review round 2).
    cpp = spec.ts_language in ("cpp", "arduino") or filename.lower().endswith(".h")
    return [
        n for n in (
            unwrap(d) for d in declarators
            if d.id != named.id and _cpp_declarator_is_function(d)
            # ⚠ The LEAF's parent, never `d`: `*q(buf2)` and `&b(y)` wrap the
            # function declarator, and `d` itself has no parameters.
            and not (cpp and _parameters_could_be_arguments(_cpp_declarator_leaf(d).parent))
        ) if n
    ]


#: Type nodes that make a parameter a TYPE rather than a value.
_UNAMBIGUOUS_PARAMETER_TYPES = frozenset({
    "primitive_type", "sized_type_specifier",
    "struct_specifier", "union_specifier", "enum_specifier", "class_specifier",
    "placeholder_type_specifier", "decltype",
})

#: Every parameter spelling a constructor argument can also parse as: `(y)`,
#: `(y = 3)` (an assignment) and `(y...)` (a pack expansion).
_PARAMETER_DECLARATIONS = frozenset({
    "parameter_declaration", "optional_parameter_declaration",
    "variadic_parameter_declaration",
})


def _abstract_could_be_expression(node) -> bool:
    """Could this abstract declarator be part of an argument expression
    (#852)? `(inputs[j])` parses as an abstract array and `(Foo(bar))` as an
    abstract function, so both could. A pointer or reference, an empty `[]`
    and a parameter list no argument can spell (`(int)`) cannot, at any depth:
    `(Foo (*)(int))` and `(Foo (&)[3])` are prototypes (review round 2)."""
    parse_budget.checkpoint()
    kind = node.type
    if kind == "abstract_array_declarator":
        if node.child_by_field_name("size") is None:
            return False
    elif kind == "abstract_function_declarator":
        if not _parameters_could_be_arguments(node):
            return False
    elif kind == "variadic_declarator":
        # `(y...)` is a pack expansion; `(Args... args)` names a parameter.
        return not node.named_children
    elif kind != "abstract_parenthesized_declarator":
        return False
    return all(
        _abstract_could_be_expression(c)
        for c in node.named_children if c.type.startswith("abstract_")
    )


def _parameters_could_be_arguments(function_declarator) -> bool:
    """Could this `name(...)` be a constructor call the grammar spelled as a
    prototype (#852)? `JsonString a(s1), b(s2);` parses exactly like
    `T f(U), g(V);`: a parameter that is a type NAME with no declared
    parameter name and nothing an expression cannot hold (`(s1)`, `(Foo)`,
    `(inputs[j])`) cannot be told from an argument, so an extra name is not
    bound for it; a default value or a bare `...` does not change that
    (`(y = 3)`, `(y...)`). A primitive, tagged, `auto` or `decltype` type, a
    qualifier, an abstract pointer or reference, a named parameter, `(void)`
    and `()` are
    unambiguous. C++ only (and a `.h`): C has no constructor call. (The FIRST declarator's
    shape is LEDGER L-21, unchanged here.)"""
    params = function_declarator.child_by_field_name("parameters")
    if params is None:
        return False
    for param in params.named_children:
        parse_budget.checkpoint()
        if param.type not in _PARAMETER_DECLARATIONS:
            continue
        # A default value is an expression either way, so it decides nothing:
        # `(y = 3)` is as ambiguous as `(y)` (review round 3).
        named = [
            c for i, c in enumerate(param.children)
            if c.is_named and c.type != "comment"
            and param.field_name_for_child(i) != "default_value"
        ]
        if not named or named[0].type in _UNAMBIGUOUS_PARAMETER_TYPES:
            continue
        if any(c.type == "type_qualifier" for c in named):
            continue
        if all(_abstract_could_be_expression(c) for c in named[1:]):
            return True
    return False


def _swift_bound_identifier(pattern_node, source_bytes: bytes) -> Optional[str]:
    """The single identifier a Swift binding pattern binds, or None.

    ⚠ None for a pattern that binds NOTHING or SEVERAL names, because an
    unnamed node is dropped and that is the pre-fix status quo, while picking
    the first of several would publish one name and lose the rest without a
    trace. The N-names case belongs to a channel, not to a name resolver
    (#731's argument).
    """
    found = []
    stack = list(pattern_node.children)
    while stack:
        parse_budget.checkpoint()
        current = stack.pop(0)
        if current.type == "simple_identifier":
            found.append(current)
            continue
        # The binding keyword lives in its own node and holds no identifier;
        # descending through it costs nothing and keeps the walk shape-agnostic.
        stack.extend(current.children)

    if len(found) != 1:
        return None
    name_node = found[0]
    return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")


#: The C++ declarator wrappers read THROUGH to the declared name, by
#: `_extract_cpp_name` and by the out-of-class reader (L-07).
_CPP_DECLARATOR_WRAPPERS = frozenset({
    "function_declarator",
    "pointer_declarator",
    "reference_declarator",
    "array_declarator",
    "parenthesized_declarator",
    "attributed_declarator",
    "init_declarator",
})


def _extract_cpp_name(name_node, source_bytes: bytes) -> Optional[str]:
    """Extract C++ symbol names from nested declarators."""
    current = name_node
    while current.type in _CPP_DECLARATOR_WRAPPERS:
        parse_budget.checkpoint()
        inner = current.child_by_field_name("declarator")
        if not inner:
            break
        current = inner

    # Prefer typed name children where available.
    if current.type in {"qualified_identifier", "scoped_identifier"}:
        name_node = current.child_by_field_name("name")
        if name_node:
            text = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8").strip()
            if text:
                return text

    subtree_name = _find_cpp_name_in_subtree(current, source_bytes)
    if subtree_name:
        return subtree_name

    text = source_bytes[current.start_byte:current.end_byte].decode("utf-8").strip()
    return text or None


_TEMPLATE_NAME_SPACING = re.compile(r"\s*([<>,()\[\]*&:])\s*")


def _cpp_template_type_name(node, source_bytes: bytes) -> Optional[str]:
    """`hash< std::pair<int,  int> >` -> `hash<std::pair<int,int>>`: a
    specialisation's name WITH its arguments (L-54), whitespace dropped around
    punctuation so one specialisation has one spelling. None when the node is
    not whole (`_cpp_template_type_is_whole`)."""
    if not _cpp_template_type_is_whole(node, source_bytes):
        return None
    text = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
    text = " ".join(text.split())
    return _TEMPLATE_NAME_SPACING.sub(r"\1", text) or None


def _cpp_template_type_is_whole(node, source_bytes: bytes) -> bool:
    """Does this `template_type`'s text close every `<` it opens? ⚠ The grammar
    can split a `>>` wrongly and leave the last `>` in an ERROR (fmt's
    `use_format_as<T, bool_constant<...<T>>::value>>`), and a name copied from
    that node is one `>` short: such a specialisation keeps its bare name, as
    before L-54, rather than publish a truncated one (L-54's corpus diff)."""
    text = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
    angle = paren = 0
    for ch in text:
        parse_budget.checkpoint()
        if ch in "([":
            paren += 1
        elif ch in ")]":
            paren -= 1
        elif paren == 0 and ch == "<":
            angle += 1
        elif paren == 0 and ch == ">":
            angle -= 1
    # A comparison inside parentheses (`B<(1>2)>`) is not a bracket.
    return angle == 0 and paren == 0 and text.rstrip().endswith(">")


def _cpp_scope_segment(node, source_bytes: bytes) -> Optional[str]:
    """One scope segment of a C++ `qualified_identifier`: `A`, `ns`, or the
    template's name for `B<T>`. None for a scope with no name to give it
    (`decltype(x)::f`)."""
    if node.type in ("template_type", "template_function"):
        node = node.child_by_field_name("name")
        if node is None:
            return None
    if node.type in ("namespace_identifier", "type_identifier", "identifier"):
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip() or None
    return None


def _cpp_owner_in_scope(segments: list[str], scope_parts: list[str]) -> str:
    """The dotted owner a qualified name's scope `segments` names from inside
    `scope_parts`. ⚠ The first segment is looked up from the innermost
    enclosing scope outward, so inside `namespace testing`,
    `testing::internal::X` names the enclosing namespace, not
    `testing.testing` (gtest in fmt's tree, found in L-07's corpus diff)."""
    base = list(scope_parts)
    for depth in range(len(scope_parts) - 1, -1, -1):
        parse_budget.checkpoint()
        if scope_parts[depth] == segments[0]:
            base = list(scope_parts[:depth])
            break
    return ".".join([*base, *segments])


def _cpp_owner_symbol(owner: str, symbols: list):
    return next(
        (s for s in reversed(symbols) if s.qualified_name == owner and s.kind in ("class", "type")),
        None,
    )


def _cpp_template_parameter_names(node, source_bytes: bytes) -> list[list[str]]:
    """The parameter names of every `template <...>` enclosing *node*, the
    innermost list first: `template <class T, int N, class... Ts>` gives
    `[["T", "N", "Ts"]]`."""
    lists: list[list[str]] = []
    current = node.parent
    while current is not None:
        parse_budget.checkpoint()
        if current.type == "template_declaration":
            params = current.child_by_field_name("parameters")
            names: list[str] = []
            for param in params.named_children if params is not None else ():
                parse_budget.checkpoint()
                name = _cpp_template_parameter_name(param, source_bytes)
                if name:
                    names.append(name)
            lists.append(names)
        current = current.parent
    return lists


def _cpp_template_parameter_name(param, source_bytes: bytes) -> Optional[str]:
    named = param.child_by_field_name("name") or param.child_by_field_name("declarator")
    if named is None:
        # `class T`, `class... Ts`, and the trailing `class TT` of a template
        # template parameter: the last identifier outside a nested list.
        for child in reversed(param.named_children):
            parse_budget.checkpoint()
            if child.type in ("type_identifier", "identifier"):
                named = child
                break
            if child.type == "type_parameter_declaration":
                return _cpp_template_parameter_name(child, source_bytes)
    if named is None:
        return None
    return source_bytes[named.start_byte:named.end_byte].decode("utf-8", errors="replace").strip() or None


def _cpp_names_the_primary(scope, parameter_lists, source_bytes: bytes) -> bool:
    """Is `B<T, N>` (a `template_type` scope) the primary template, i.e. are
    its arguments exactly one enclosing template's own parameters, in order?
    `template <class T> void B<T>::f()` is; `B<T*>::f` and `B<int>::g` are not."""
    arguments = scope.child_by_field_name("arguments")
    if arguments is None:
        return False
    written = [
        " ".join(source_bytes[a.start_byte:a.end_byte].decode("utf-8", errors="replace").split()).removesuffix("...").strip()
        for a in arguments.named_children
        if a.type != "comment"
    ]
    return bool(written) and any(written == names for names in parameter_lists)


def _cpp_resolve_owner(qualified, source_bytes: bytes, scope_parts, symbols):
    """The owner a qualified name's scope names, and its class in the file.

    ⚠⚠ L-54: resolved ONE SEGMENT AT A TIME, because each segment of
    `O<int>::I<char>` decides alone (review of L-54 found an all-or-nothing
    lookup orphaning that body). A segment written with arguments:
    - names a class of that spelling in the file when there is one;
    - names the PRIMARY template when its arguments are exactly an enclosing
      template's own parameters (`template <class T> void B<T>::f()`);
    - otherwise keeps its arguments, found or not: `hash<A>::h` in a `.cpp`
      whose header declares `hash<A>` is `hash<A>.h` with no parent, never
      the source-ordered `hash.h~N`, and `B<U*>::f` is never guessed onto the
      primary `B` (a wrong owner is a confident false edge; review).
    ⚠⚠ One exception, and C++ states it: under ANY enclosing `template <>`,
    a definition whose scope names no class in the file SPECIALISES THE
    PRIMARY'S MEMBER (`template <> float FloatingPoint<float>::Max()`,
    gtest; `template <> void O<int>::I::g()`; `template <> template <class
    U> void A<int>::f(U)`). A member of a class specialisation defined
    elsewhere is written WITHOUT `template <>`, so the wrapper is what tells
    them apart. Its name keeps the arguments (`FloatingPoint<float>.Max`,
    L-54) and its owner is the same path with every argument-bearing segment
    that named no class read as its primary (`FloatingPoint`, `O.I`, `A`).
    ⚠ Keyed on the property, not a spelling: review found it first for the
    last scope only, then under the nearest `template` only.
    Returns `(segments, last_node, owner, owner_symbol)` or None.
    """
    chosen: list[str] = []
    parameter_lists: Optional[list[list[str]]] = None
    # `chosen` with every segment that kept arguments naming no class read as
    # its primary: the owner, if this is a member specialisation.
    primary_chain: list[str] = []
    current = qualified
    while current is not None and current.type == "qualified_identifier":
        parse_budget.checkpoint()
        scope = current.child_by_field_name("scope")
        if scope is None:
            return None
        bare = _cpp_scope_segment(scope, source_bytes)
        if bare is None:
            return None
        segment = bare
        if scope.type == "template_type":
            full = _cpp_template_type_name(scope, source_bytes) or bare
            if _cpp_owner_symbol(_cpp_owner_in_scope([*chosen, full], scope_parts), symbols) is not None:
                segment = full
            else:
                if parameter_lists is None:
                    parameter_lists = _cpp_template_parameter_names(qualified, source_bytes)
                segment = bare if _cpp_names_the_primary(scope, parameter_lists, source_bytes) else full
        chosen.append(segment)
        primary_chain.append(bare if segment != bare and _cpp_owner_symbol(
            _cpp_owner_in_scope(chosen, scope_parts), symbols) is None else segment)
        current = current.child_by_field_name("name")
    if current is None or not chosen:
        return None
    owner = _cpp_owner_in_scope(chosen, scope_parts)
    owner_symbol = _cpp_owner_symbol(owner, symbols)
    if owner_symbol is None and primary_chain != chosen and _cpp_is_explicit_specialisation(qualified):
        owner_symbol = _cpp_owner_symbol(_cpp_owner_in_scope(primary_chain, scope_parts), symbols)
    return chosen, current, owner, owner_symbol


def _cpp_is_explicit_specialisation(node) -> bool:
    """Is *node* under a `template <>`, at any depth up to its class body?
    *node* may be the qualified NAME of a class head (`struct O<int>::I<char>`),
    whose own specifier is skipped. ⚠ ANY enclosing one, not the nearest:
    `template <> template <class U> void A<int>::f(U)` specialises the
    primary's member template, and its nearest header is `template <class U>`
    (review of L-54)."""
    current = node.parent
    if current is not None and current.type in _C_FAMILY_MACRO_HEADS:
        name = current.child_by_field_name("name")
        if name is not None and name.start_byte == node.start_byte and name.end_byte == node.end_byte:
            current = current.parent
    while current is not None:
        parse_budget.checkpoint()
        if current.type == "template_declaration":
            params = current.child_by_field_name("parameters")
            if params is not None and not params.named_children:
                return True
        if current.type in ("class_specifier", "struct_specifier", "union_specifier", "translation_unit"):
            return False
        current = current.parent
    return False


def _cpp_qualified_record(
    node,
    symbol: Symbol,
    source_bytes: bytes,
    filename: str,
    scope_parts: list[str],
    symbols: list,
) -> Symbol:
    """A C++ class, struct, union or enum DEFINED with a qualified name, as
    its owner's member (LEDGER L-46).

    ⚠⚠ The pimpl `class Widget { class Impl; };` then `class Widget::Impl {
    ... };` was `Impl#class`, so `void Widget::Impl::go() {}` (named
    `Widget.Impl.go` by L-07) found no owner, and `struct a::W::I` was named
    `W::I` with the `::` in it. The scope joins the enclosing namespaces as
    L-07's out-of-line bodies do, and a class of that name in the file is the
    parent. The member walk below reads the qualified name off this symbol, so
    the members follow it. C++ requires the nested class to be declared in its
    owner first, so the owner is already in `symbols`.
    """
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.type != "qualified_identifier":
        return symbol
    # `class ::A::B {}`: a leading `::` names the global scope, so the owner is
    # looked up from the file scope, not the enclosing namespaces.
    if name_node.child_by_field_name("scope") is None:
        name_node = name_node.child_by_field_name("name")
        scope_parts = []
        if name_node is None or name_node.type != "qualified_identifier":
            return symbol
    resolved = _cpp_resolve_owner(name_node, source_bytes, scope_parts, symbols)
    if resolved is None:
        return symbol
    _segments, last, owner, owner_symbol = resolved
    # A specialisation `A::B<int>` keeps its arguments, as the same
    # specialisation written inside `A` does (L-54).
    name = (
        _cpp_template_type_name(last, source_bytes) if last.type == "template_type" else None
    ) or _cpp_scope_segment(last, source_bytes)
    if not name:
        return symbol
    qualified = f"{owner}.{name}"
    return dataclasses.replace(
        symbol,
        id=make_symbol_id(filename, qualified, symbol.kind),
        name=name,
        qualified_name=qualified,
        parent=owner_symbol.id if owner_symbol is not None else None,
        keywords=list(symbol.keywords),
        decorators=list(symbol.decorators),
        call_references=list(symbol.call_references),
    )


def _names_a_namespace(owner: str, scope_parts) -> bool:
    """Is `owner` one of the namespaces `scope_parts` opens (`a`, `a.b`)?"""
    return any(owner == ".".join(scope_parts[:k]) for k in range(1, len(scope_parts) + 1))


def _cpp_out_of_class_declarator(node):
    """The `qualified_identifier` naming a function DEFINITION (`A::run`,
    L-07); None for anything else."""
    fn = node
    if fn.type == "template_declaration":
        fn = next((c for c in fn.named_children if c.type == "function_definition"), None)
    if fn is None or fn.type != "function_definition":
        return None
    current = fn.child_by_field_name("declarator")
    while current is not None and current.type in _CPP_DECLARATOR_WRAPPERS:
        parse_budget.checkpoint()
        current = current.child_by_field_name("declarator")
    if current is None or current.type != "qualified_identifier":
        return None
    return current


def _cpp_out_of_class_member(
    node,
    symbol: Symbol,
    source_bytes: bytes,
    filename: str,
    scope_parts: list[str],
    symbols: list,
    qualified_records: Optional[dict] = None,
) -> Symbol:
    """A C++ definition named by a qualified declarator, as the member it is.

    ⚠⚠ LEDGER L-07: `int A::run() {}` was a bare `run#function` beside the
    class's `A.run#method`, because the name kept only the declarator's last
    segment. The scope is the owner, joined to any enclosing namespace, and the
    body is named as Pascal's bodies are since #844:
    - a class or struct of that name in the file owns it as a `method`;
    - a namespace makes it a `function`: an enclosing `namespace` block, or
      a scope something in the file is qualified under with no owner;
      ⚠⚠ an out-of-line METHOD body is not that evidence, or the first
      `DBImpl::Recover` in a `.cpp` beside its `.h` would make every later
      `DBImpl::` body a function (measured on leveldb, review of the draft);
      ⚠⚠ nor is the QUALIFIER of a type defined with a qualified name
      (L-46): leveldb's `db_impl.cc` defines `struct DBImpl::Writer`, and
      counting it made every `DBImpl::` body after it a function (L-46's
      corpus diff). The namespaces ENCLOSING that definition still count
      (`namespace n { struct W::I {}; } void n::f() {}`, review of L-46);
    - otherwise the owner is in another file (a `.cpp` beside its `.h`) and it
      is a `method` with no `parent`.
    C++ requires the class to be declared before an out-of-line definition, so
    the owner is already in `symbols` when the walk reaches the body.
    """
    declarator = _cpp_out_of_class_declarator(node)
    if declarator is None:
        return symbol
    resolved = _cpp_resolve_owner(declarator, source_bytes, scope_parts, symbols)
    if resolved is None:
        return symbol
    _segments, last, owner, owner_symbol = resolved
    # `::f` names no scope; `A::run` is `run`, and `A::f<int>` is `f`.
    if last.type == "template_function":
        last = last.child_by_field_name("name") or last
    name = source_bytes[last.start_byte:last.end_byte].decode("utf-8").strip()
    if not name:
        return symbol
    qualified = f"{owner}.{name}"
    records = qualified_records or {}
    if owner_symbol is not None:
        kind, parent = "method", owner_symbol.id
    elif _names_a_namespace(owner, scope_parts) or any(
        any(_names_a_namespace(owner, parts) for parts in records[s.id])
        if s.id in records
        else (s.parent is None and s.kind != "method" and s.qualified_name.startswith(owner + "."))
        for s in symbols
    ):
        kind, parent = "function", None
    else:
        kind, parent = "method", None
    return dataclasses.replace(
        symbol,
        id=make_symbol_id(filename, qualified, kind),
        name=name,
        qualified_name=qualified,
        kind=kind,
        parent=parent,
        keywords=list(symbol.keywords),
        decorators=list(symbol.decorators),
        call_references=list(symbol.call_references),
    )


def _find_cpp_name_in_subtree(node, source_bytes: bytes) -> Optional[str]:
    """Best-effort extraction of a callable/type name from a declarator subtree."""
    parse_budget.checkpoint()
    direct_types = {"identifier", "field_identifier", "operator_name", "destructor_name", "type_identifier"}
    if node.type in direct_types:
        text = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
        return text or None

    if node.type in {"qualified_identifier", "scoped_identifier"}:
        name_node = node.child_by_field_name("name")
        if name_node:
            return _find_cpp_name_in_subtree(name_node, source_bytes)

    for child in node.children:
        parse_budget.checkpoint()
        if not child.is_named:
            continue
        found = _find_cpp_name_in_subtree(child, source_bytes)
        if found:
            return found
    return None


def _build_signature(node, spec: LanguageSpec, source_bytes: bytes) -> str:
    """Build a clean signature from AST node."""
    if node.type == "template_declaration":
        inner = node.child_by_field_name("declaration")
        if not inner:
            for child in reversed(node.children):
                parse_budget.checkpoint()
                if child.is_named:
                    inner = child
                    break

        if inner:
            body = inner.child_by_field_name("body")
            end_byte = body.start_byte if body else inner.end_byte
        else:
            end_byte = node.end_byte
    elif spec.ts_language == "csharp" and node.type == "property_declaration":
        # C# properties use 'accessors' field instead of 'body'
        body = node.child_by_field_name("accessors")
        end_byte = body.start_byte if body else node.end_byte
    elif spec.ts_language == "kotlin":
        # Kotlin uses no named fields; find body child by type
        body = None
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in ("function_body", "class_body", "enum_class_body"):
                body = child
                break
        end_byte = body.start_byte if body else node.end_byte
    else:
        # Find the body child to determine where signature ends
        body = node.child_by_field_name("body")

        if body:
            # Signature is from start of node to start of body
            end_byte = body.start_byte
        else:
            end_byte = node.end_byte
    
    sig_bytes = source_bytes[node.start_byte:end_byte]
    sig_text = sig_bytes.decode("utf-8").strip()
    
    # Clean up: remove trailing '{', ':', etc.
    sig_text = sig_text.rstrip("{: \n\t")
    
    return sig_text


def _nearest_cpp_template_wrapper(node):
    """Return closest enclosing template_declaration (if any)."""
    current = node
    wrapper = None
    while current.parent and current.parent.type == "template_declaration":
        parse_budget.checkpoint()
        wrapper = current.parent
        current = current.parent
    return wrapper


def _is_cpp_type_container(node) -> bool:
    """C++ node types that can contain methods."""
    return node.type in {"class_specifier", "struct_specifier", "union_specifier"}


_C_FAMILY_TYPE_SPECIFIERS = frozenset(
    {"struct_specifier", "union_specifier", "enum_specifier", "class_specifier"}
)


def _is_bodiless_type_specifier(node) -> bool:
    """A C-family type specifier with no `body` is a REFERENCE, not a declaration (#830).

    tree-sitter-c and tree-sitter-cpp spell `struct S { ... }` (a definition),
    `struct S` inside a declarator, parameter, cast, `sizeof` or typedef
    target (a reference) and `struct S;` (a forward declaration) with ONE
    node type per keyword, so every mention of a type used to be published
    as a declaration of it: `struct S { struct Other *link; }` declared a
    nested type `S.Other` the file never defines.

    ⚠ The forward declaration is DECIDED, not incidental: it yields nothing.
    It carries only the name, and a header forward-declaring forty classes
    would otherwise publish forty memberless `class` symbols, each a second
    declaration beside the real one. A function prototype is different
    because it carries the signature a caller reads.
    """
    return node.type in _C_FAMILY_TYPE_SPECIFIERS and node.child_by_field_name("body") is None


def _drop_redundant_c_prototypes(symbols: list[Symbol], source_bytes: bytes) -> list[Symbol]:
    """A C prototype is a mention: one symbol per declared function (#835).

    A prototype whose definition is in the same file yields nothing (the
    definition is the symbol), and a second prototype of a name already
    declared yields nothing (the first is the symbol, and its id does not
    move when a redundant re-declaration is added: review round 1). C has
    no overloading, so name equality is exact. A prototype is the
    `function` whose bytes end in `;` (a `declaration`); a definition's end
    in `}`. ⚠ C only: in C++ `int f(int); int f(double) {}` are two
    overloads under one qualified name, and a by-name drop would lose a real
    declaration. ⚠ Applied at the ROOT of `_walk_tree`, not at a caller, so
    the `.h`-as-C fallback in `_parse_cpp_symbols` inherits it (review
    round 1 found a header publishing two `f` where a `.c` published one).
    """
    def _text(s: Symbol) -> bytes:
        return source_bytes[s.byte_offset:s.byte_offset + s.byte_length].rstrip()

    defined = {s.qualified_name for s in symbols if s.kind == "function" and _text(s).endswith(b"}")}
    kept: list[Symbol] = []
    declared: set[str] = set()
    for s in symbols:
        parse_budget.checkpoint()
        if s.kind == "function" and _text(s).endswith(b";"):
            if s.qualified_name in defined or s.qualified_name in declared:
                continue
            declared.add(s.qualified_name)
        kept.append(s)
    return kept


def _is_c_family_function_declaration(node, language: str) -> bool:
    """The prototype gate for all three spec copies (#835).

    C asks PER DECLARATOR (`_cpp_declarator_is_function`): the declarator that
    binds the name must be a `function_declarator`, so `struct S *make(void);`
    is a prototype and `int (*fp)(int);` is a variable. ⚠ C++ keeps its
    older SUBTREE rule for a file-scope `declaration` (any function
    declarator under its first declarator), which is why `int (*fp)(int);`
    is a `function` there (#755). #850 narrowed it at block scope and out of
    lambdas; see `_is_cpp_function_declaration`.
    """
    if language == "c":
        if node.type != "declaration":
            return True
        # #850: the first declarator, or a later prototype after a variable
        # (`void (*hp)(int), helper(int);` declares `helper`), as C++ asks.
        declarator = node.child_by_field_name("declarator")
        return (declarator is not None and _cpp_declarator_is_function(declarator)) or _later_prototype(node)
    return _is_cpp_function_declaration(node)


def _c_family_function_declarator(node):
    """The first declarator of `node` that declares a function, or None (#850).

    Asked per declarator, so `void (*hp)(int), helper(int);` answers `helper`
    in either order; both the gate and the name read this, so the declaration
    is kept for the declarator that names it.
    """
    for declarator in node.children_by_field_name("declarator"):
        parse_budget.checkpoint()
        if _cpp_declarator_is_function(declarator):
            return declarator
    return None


def _in_block_scope(node) -> bool:
    """Is a C-family `declaration` inside a function body (#850)?"""
    parent = node.parent
    while parent is not None:
        parse_budget.checkpoint()
        if parent.type == "compound_statement":
            return True
        if parent.type in ("translation_unit", "declaration_list", "field_declaration_list"):
            return False
        parent = parent.parent
    return False


def _is_cpp_function_declaration(node) -> bool:
    """True if a C++ declaration node is function-like."""
    if node.type not in {"declaration", "field_declaration"}:
        return True

    declarator = node.child_by_field_name("declarator")
    if not declarator:
        return False
    if node.type == "field_declaration":
        # A MEMBER is a function when the declarator that binds its NAME is a
        # `function_declarator`. `void (*fp)(int);` holds one too, but the name
        # is bound by the pointer inside it: a function-pointer member is data,
        # and it was indexed as a method until #755 gave data a channel.
        # ⚠ `declaration` keeps the subtree rule below: a file-scope variable
        # has no channel in C++, so re-grading `int (*gfp)(int);` there would
        # trade a wrong kind for an absence.
        return _cpp_declarator_is_function(declarator)
    # ⚠⚠ #850, three changes to #755's subtree rule and nothing else:
    # - the walk never enters a `lambda_expression`: the Arduino grammar
    #   spells a lambda's parameter list `abstract_function_declarator`, so
    #   `auto l = [](int a) {...};` was a function at any scope;
    # - at BLOCK scope a variable emits nothing whatever its shape, as a local
    #   `int x` does, so a first declarator whose name is certainly bound by a
    #   pointer, reference or array (`int (*fp)(int);`) does not
    #   count; #833's prototype exemption had published it at file scope.
    # - a later declarator counts when it is a bare prototype, at any scope
    #   and as C asks it (`void (*hp)(int), helper(int);`, `int x, y(int);`).
    # A shape only error recovery produces keeps the old answer: UNKNOWN is not
    # a variable. File scope keeps `int (*gfp)(int);` a `function` (#755).
    declarators = node.children_by_field_name("declarator")
    first = declarators[0]
    if _declarator_subtree_has_function(first) and not (
        _in_block_scope(node) and _declarator_binds_variable(first)
    ):
        return True
    # A later bare prototype counts at any scope, the question C asks too
    # (#835: one gate, identical bytes, identical answers).
    return _later_prototype(node)


def _later_prototype(node) -> bool:
    """A declaration whose FIRST declarator certainly binds a variable and a
    later one is a bare prototype: `int x, y(int);` declares `y` (#850).
    ⚠ Only when the first is certain and the declaration parsed cleanly:
    error recovery turns a constructor's member-initialiser list
    (`: a_(a), b_(b) {}`) and an Objective-C message into exactly this shape."""
    declarators = node.children_by_field_name("declarator")
    return (
        len(declarators) > 1
        and not node.has_error
        and _declarator_binds_variable(declarators[0])
        and any(_cpp_declarator_is_function(d) for d in declarators[1:])
    )


def _declarator_subtree_has_function(node) -> bool:
    """A function declarator anywhere under `node`, never inside a lambda
    (#850)."""
    parse_budget.checkpoint()
    if node.type in {"function_declarator", "abstract_function_declarator"}:
        return True
    if node.type == "lambda_expression":
        return False
    return any(c.is_named and _declarator_subtree_has_function(c) for c in node.children)


#: Identifier node types a declarator binds as a plain name.
_CPP_PLAIN_NAME_TYPES = frozenset({"identifier", "field_identifier"})


def _declarator_binds_variable(declarator) -> bool:
    """Is the name `declarator` binds certainly a variable (#850)? The
    innermost operator decides, as C reads it: `(*fp)(int)` is a pointer,
    `(*make(int))(int)` a function. False for a shape it cannot read."""
    bound = declarator
    if bound.type == "init_declarator":
        bound = bound.child_by_field_name("declarator") or bound
    leaf = _cpp_declarator_leaf(bound)
    parent = leaf.parent
    if parent is None or parent.type == "function_declarator":
        return False
    if parent.type in ("pointer_declarator", "reference_declarator", "array_declarator"):
        return True
    if parent.type == "parenthesized_declarator":
        # `(*fp)` parenthesises a pointer and is caught above; a bare `(x)`
        # is also how the grammar reads a call (`a_(a)`), so it is UNKNOWN.
        return False
    return leaf.type in _CPP_PLAIN_NAME_TYPES and parent.type in ("declaration", "init_declarator")


def _cpp_declarator_is_function(declarator) -> bool:
    """Does THIS declarator declare a function? The one question both member
    channels ask, per declarator: `int g(), y;` is a method and a field."""
    leaf = _cpp_declarator_leaf(declarator)
    return leaf.parent is not None and leaf.parent.type == "function_declarator"


#: Declarator nodes between a declaration and the name it binds: `int *p`,
#: `int &r`, `int arr[3]`, `int (x)`, and the `function_declarator` of both a
#: prototype and a function pointer.
_CPP_DECLARATOR_WRAPPERS = frozenset({
    "pointer_declarator",
    "reference_declarator",
    "array_declarator",
    "parenthesized_declarator",
    "function_declarator",
})


def _cpp_declarator_leaf(declarator):
    """The node a declarator finally binds: an identifier, an operator name, a
    destructor name.

    ⚠ A reference declarator exposes its inner declarator as a CHILD with no
    field name, where the other forms use the `declarator` field, so both are
    tried.
    """
    node = declarator
    while node.type in _CPP_DECLARATOR_WRAPPERS:
        # ⚠ Never into an ERROR node: the grammar errors on the `H::` of a
        # pointer-to-member and still exposes the declarator beside it.
        parse_budget.checkpoint()
        inner = node.child_by_field_name("declarator") or next(
            (c for c in node.named_children if c.type != "ERROR"), None
        )
        if inner is None:
            break
        node = inner
    return node


def _extract_cpp_namespace_name(node, source_bytes: bytes) -> Optional[str]:
    """Extract namespace name from a namespace_definition node."""
    name_node = node.child_by_field_name("name")
    if not name_node:
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in {"namespace_identifier", "identifier"}:
                name_node = child
                break

    if not name_node:
        return None

    name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8").strip()
    return name or None


#: Declarations no C source can spell, so a C++ parse holding one outside an
#: ERROR is a C++ header (L-52). ⚠ Not `linkage_specification`: a C header's
#: `extern "C" {` guard is read by the C++ grammar as exactly that.
_CPP_ONLY_DECLARATIONS = frozenset({
    "namespace_definition",
    "class_specifier",
    "template_declaration",
    "access_specifier",
    "using_declaration",
    "alias_declaration",
    "namespace_alias_definition",
})


def _has_cpp_only_construct(root) -> bool:
    """Does this C++ parse hold a declaration no C source can spell, outside
    an ERROR? A function body is not entered: a declaration is what decides."""
    stack = [root]
    while stack:
        parse_budget.checkpoint()
        node = stack.pop()
        if node.type in _CPP_ONLY_DECLARATIONS:
            return True
        stack.extend(
            c for c in node.children if c.type not in ("ERROR", "compound_statement")
        )
    return False


def _looks_like_cpp_header(source_bytes: bytes) -> bool:
    """Heuristic: detect obvious C++ constructs in `.h` content."""
    text = source_bytes.decode("utf-8", errors="ignore")
    cpp_markers = (
        "namespace ",
        "class ",
        "template<",
        "template <",
        "constexpr",
        "noexcept",
        "[[",
        "std::",
        "using ",
        "::",
        "public:",
        "private:",
        "protected:",
        "operator",
        "typename",
    )
    return any(marker in text for marker in cpp_markers)


def _count_error_nodes(node) -> int:
    """Count parser ERROR nodes in a syntax tree subtree."""
    count = 1 if node.type == "ERROR" else 0
    for child in node.children:
        parse_budget.checkpoint()
        count += _count_error_nodes(child)
    return count


def _extract_docstring(node, spec: LanguageSpec, source_bytes: bytes) -> str:
    """Extract docstring using language-specific strategy."""
    if spec.docstring_strategy == "next_sibling_string":
        return _extract_python_docstring(node, source_bytes)
    elif spec.docstring_strategy == "preceding_comment":
        return _extract_preceding_comments(node, source_bytes)
    return ""


def _extract_python_docstring(node, source_bytes: bytes) -> str:
    """Extract Python docstring from first statement in body."""
    body = node.child_by_field_name("body")
    if not body or body.child_count == 0:
        return ""
    
    # Find first expression_statement in body (function docstrings)
    for child in body.children:
        parse_budget.checkpoint()
        if child.type == "expression_statement":
            # Check if it's a string
            expr = child.child_by_field_name("expression")
            if expr and expr.type == "string":
                doc = source_bytes[expr.start_byte:expr.end_byte].decode("utf-8")
                return _strip_quotes(doc)
            # Handle tree-sitter-python 0.21+ string format
            if child.child_count > 0:
                first = child.children[0]
                if first.type in ("string", "concatenated_string"):
                    doc = source_bytes[first.start_byte:first.end_byte].decode("utf-8")
                    return _strip_quotes(doc)
        # Class docstrings are directly string nodes in the block
        elif child.type == "string":
            doc = source_bytes[child.start_byte:child.end_byte].decode("utf-8")
            return _strip_quotes(doc)
    
    return ""


def _strip_quotes(text: str) -> str:
    """Strip quotes from a docstring."""
    text = text.strip()
    if text.startswith('"""') and text.endswith('"""'):
        return text[3:-3].strip()
    if text.startswith("'''") and text.endswith("'''"):
        return text[3:-3].strip()
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1].strip()
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1].strip()
    return text


def _extract_preceding_comments(node, source_bytes: bytes) -> str:
    """Extract comments that immediately precede a node."""
    comments = []

    # Walk backwards through siblings, skipping past annotations/decorators
    prev = node.prev_named_sibling
    while prev and prev.type in ("annotation", "marker_annotation"):
        parse_budget.checkpoint()
        prev = prev.prev_named_sibling
    while prev and prev.type in ("comment", "line_comment", "block_comment", "documentation_comment", "pod"):
        parse_budget.checkpoint()
        comment_text = source_bytes[prev.start_byte:prev.end_byte].decode("utf-8")
        comments.insert(0, comment_text)
        prev = prev.prev_named_sibling
    
    if not comments:
        return ""
    
    docstring = "\n".join(comments)
    return _clean_comment_markers(docstring)


def _clean_comment_markers(text: str) -> str:
    """Clean comment markers from docstring."""
    # POD block: strip directive lines (=pod, =head1, =cut, etc.), keep content
    if text.lstrip().startswith("="):
        content_lines = []
        for line in text.split("\n"):
            parse_budget.checkpoint()
            stripped = line.strip()
            if stripped.startswith("="):
                continue
            content_lines.append(stripped)
        return "\n".join(content_lines).strip()

    lines = text.split("\n")
    cleaned = []
    for line in lines:
        parse_budget.checkpoint()
        line = line.strip()
        # Remove leading comment markers (order matters: longer prefixes first)
        if line.startswith("/**"):
            line = line[3:]
        elif line.startswith("//!"):
            line = line[3:]
        elif line.startswith("///"):
            line = line[3:]
        elif line.startswith("//"):
            line = line[2:]
        elif line.startswith("/*"):
            line = line[2:]
        elif line.startswith("*"):
            line = line[1:]
        elif line.startswith("#"):
            line = line[1:]

        # Remove trailing */
        if line.endswith("*/"):
            line = line[:-2]

        cleaned.append(line.strip())

    return "\n".join(cleaned).strip()


def _kotlin_misread_annotations(node, source_bytes: bytes) -> list[str]:
    """Annotations tree-sitter-kotlin read as an expression BEFORE `node` (L-462).

    `@B("x")` above an expression-bodied `fun f() = g(this)` followed by
    another declaration parses as a `prefix_expression`: the annotation `@B`
    applied to the parenthesised expression `("x")`, which is really the
    annotation's own argument list. Annotations stacked above it nest as
    further `prefix_expression`s. The result is the declaration's previous
    sibling, so the annotations never reach its `modifiers`.

    Only that exact shape is read back: a chain of annotation-led
    `prefix_expression`s whose innermost operand is a parenthesised
    expression starting at the byte where its annotation's name ends, on the
    line before the declaration. A real annotated expression statement (in a
    function body or a `.kts` script, e.g. `@Suppress("X")` over `legacy()`)
    has an operand that is not glued to the annotation, so it is left alone.
    Each annotation keeps its source text.
    """
    prev = node.prev_named_sibling
    if prev is None or prev.type != "prefix_expression":
        return []
    between = source_bytes[prev.end_byte:node.start_byte].decode("utf-8", "replace")
    if between.strip() or between.count("\n") != 1:
        return []
    out: list[str] = []
    cur = prev
    while True:
        parse_budget.checkpoint()
        kids = cur.named_children
        if cur.type != "prefix_expression" or len(kids) != 2 or kids[0].type != "annotation":
            return []
        ann, operand = kids
        if operand.type == "prefix_expression":
            out.append(source_bytes[ann.start_byte:ann.end_byte].decode("utf-8", "replace").strip())
            cur = operand
            continue
        if operand.type != "parenthesized_expression" or operand.start_byte != ann.end_byte:
            return []
        out.append(source_bytes[ann.start_byte:operand.end_byte].decode("utf-8", "replace").strip())
        return out


def _extract_decorators(node, spec: LanguageSpec, source_bytes: bytes) -> list[str]:
    """Extract decorators/attributes from a node."""
    if not spec.decorator_node_type:
        return []

    decorators = []
    kinds = {spec.decorator_node_type, *spec.decorator_alt_node_types}

    if spec.decorator_container_node_type:
        # Java (L-448): annotations are children of the declaration's own
        # `modifiers` node. Only the declaration's direct container counts, so
        # a parameter's or a record component's annotation stays its own.
        for child in node.children:
            parse_budget.checkpoint()
            if child.type != spec.decorator_container_node_type:
                continue
            for inner in child.children:
                parse_budget.checkpoint()
                if inner.type in kinds:
                    decorator_text = source_bytes[inner.start_byte:inner.end_byte].decode("utf-8")
                    decorators.append(decorator_text.strip())
        if spec.ts_language == "kotlin":
            decorators = _kotlin_misread_annotations(node, source_bytes) + decorators
    elif spec.decorator_from_children:
        # C#: attribute_list nodes are direct children of the declaration
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in kinds:
                decorator_text = source_bytes[child.start_byte:child.end_byte].decode("utf-8")
                decorators.append(decorator_text.strip())
    if not decorators and not spec.decorator_container_node_type:
        # (L-448) A grammar can put a declaration's decorators in its children
        # or before it, depending on the declaration: a Dart class annotation
        # is a child, a Dart method's precedes it. With none among the
        # children, read the preceding siblings. For every spec without
        # `decorator_from_children` (Python, Rust, TypeScript) this is the
        # only walk, as before.
        prev = node.prev_named_sibling
        while prev and prev.type in kinds:
            parse_budget.checkpoint()
            decorator_text = source_bytes[prev.start_byte:prev.end_byte].decode("utf-8")
            decorators.insert(0, decorator_text.strip())
            prev = prev.prev_named_sibling

    return decorators


def _python_name_is_constant(name: str) -> bool:
    """The module-level constant convention, asked of a class-body name too."""
    return name.isupper() or (len(name) > 1 and name[0].isupper() and "_" in name)


def _extract_python_class_fields(
    class_node, class_symbol, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every binding of ONE plain name in a Python class body is state (#784).

    `x: int`, `x: int = 0`, `x = 0` and `X = 0` each declare a member the class
    owns. UPPER_CASE is a `constant`, anything else a `field`; the name, the
    annotation and the default all live in the signature.

    ⚠⚠ **There is NO gate on what kind of class this is, and there was one.**
    #355 indexed annotated names for "field-centric" classes only -- a
    dataclass or attrs decorator, or a base NAMED `BaseModel` -- and left every
    other class's state absent on purpose. jjg reversed that on 2026-09-19, for
    consistency with Java (#735), PHP (#743), Kotlin, Swift and C++ (#755). The
    gate was also a guard written against a spelling: `class Child(Base)` with
    `Base(BaseModel)` matched no name and got nothing.

    ⚠ A `ClassVar` is class state and is indexed. #355 skipped it because it
    is not a DATACLASS field, which answers a narrower question than this one.

    ⚠ A class whose body does not parse (`has_error`) yields no state at all,
    which was #355's guard and now reaches every class.

    ⚠ Not a binding of one plain name, and so not indexed: a dunder
    (`__slots__`, class machinery), a tuple, subscript or attribute target, an
    augmented assignment, and anything nested under `if`/`try` or inside a
    method. Only the class body's OWN statements are read.
    """
    if class_node.has_error:
        return []

    block = next((c for c in class_node.children if c.type == "block"), None)
    if block is None:
        return []

    fields: list[Symbol] = []
    for stmt in block.children:
        # The grammar wraps a statement-level assignment in an
        # `expression_statement`; older versions exposed it directly.
        parse_budget.checkpoint()
        if stmt.type == "expression_statement" and stmt.named_child_count == 1:
            stmt = stmt.named_children[0]
        if stmt.type != "assignment":
            continue
        # `a = b = 1` nests: the right side of the outer assignment is the
        # inner one, and every plain name in the chain is bound. A tuple,
        # subscript or attribute target is not a name and is passed over.
        link = stmt
        while link is not None and link.type == "assignment":
            parse_budget.checkpoint()
            left = link.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                fname = source_bytes[left.start_byte:left.end_byte].decode("utf-8", errors="replace")
                if not (fname.startswith("__") and fname.endswith("__")):
                    fields.append(_python_class_state_symbol(
                        fname, stmt, class_symbol, source_bytes, filename, language
                    ))
            link = link.child_by_field_name("right")
    return fields


def _python_class_state_symbol(
    fname: str, stmt, class_symbol, source_bytes: bytes, filename: str, language: str
) -> Symbol:
    """One class-state symbol spanning its whole statement."""
    kind = "constant" if _python_name_is_constant(fname) else "field"
    qualified_name = f"{class_symbol.qualified_name}.{fname}"
    body = source_bytes[stmt.start_byte:stmt.end_byte]
    return Symbol(
        id=make_symbol_id(filename, qualified_name, kind),
        file=filename,
        name=fname,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        signature=body.decode("utf-8", errors="replace").strip(),
        docstring="",
        decorators=[],
        keywords=[],
        parent=class_symbol.id,
        line=stmt.start_point[0] + 1,
        end_line=stmt.end_point[0] + 1,
        byte_offset=stmt.start_byte,
        byte_length=len(body),
        content_hash=compute_content_hash(body),
    )


_VARIABLE_FUNCTION_TYPES = frozenset({
    "arrow_function",
    "function_expression",
    "generator_function",
})


def _js_value_is_a_function(declarator) -> bool:
    """Whether a `variable_declarator`'s value is an arrow, a function
    expression or a generator function.

    ⚠⚠ THE ONE ANSWER, asked by the JS binder (which declines such a
    declarator), by `_variable_function_name` (which names it) and by the Vue
    and Svelte hand walks (L-42). The walks used to copy the binder's decline,
    but the binder's decline is a hand-off to `_extract_variable_function` and
    theirs had no receiver, so `const f = () => 1` in a component script
    published nothing.
    """
    value_node = declarator.child_by_field_name("value")
    return value_node is not None and value_node.type in _VARIABLE_FUNCTION_TYPES


def _variable_function_name(declarator, source_bytes: bytes) -> Optional[str]:
    """The name a `variable_declarator` binds to a function, or None.

    None for a destructured binding, even with a function value: a `.js`
    file publishes nothing for `const { a } = () => 1`, and neither do the
    component walks.
    """
    name_node = declarator.child_by_field_name("name")
    if not name_node or name_node.type != "identifier":
        return None  # destructuring or other non-simple binding
    if not _js_value_is_a_function(declarator):
        return None  # not a function assignment
    return source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")


def _bound_function_header(stmt, value, source_bytes: bytes) -> Optional[str]:
    """The header of a function bound by a declaration, an assignment or a class field.

    `const f = function (a) {...}`, `const g = (a) => {...}`,
    `res.send = function send(body) {...}` and the class field
    `handler = (e) => {...}` used to store the whole statement, body
    included, because the statement node has no `body` field. A plain
    `function f(a)` stores only its header, so these rows carried every
    line of the function into each search result, and words in the body
    matched searches (L-291). The header ends where the function's own body
    starts. None when the value has no body inside the statement.
    """
    body = value.child_by_field_name("body") if value is not None else None
    if body is None or not (stmt.start_byte <= body.start_byte <= stmt.end_byte):
        return None
    sig = source_bytes[stmt.start_byte:body.start_byte].decode("utf-8", "replace").strip()
    return sig.rstrip("{: \n\t")


def _bound_function_signature(stmt, value, spec: LanguageSpec, source_bytes: bytes) -> str:
    """`_bound_function_header`, or the statement's ordinary signature without one."""
    header = _bound_function_header(stmt, value, source_bytes)
    return header if header is not None else _build_signature(stmt, spec, source_bytes)


def _extract_variable_function(
    node,
    spec: LanguageSpec,
    source_bytes: bytes,
    filename: str,
    language: str,
    parent_symbol: Optional[Symbol] = None,
) -> Optional[Symbol]:
    """Extract a function from `const name = () => {}` or `const name = function() {}`."""
    # node is a variable_declarator
    name = _variable_function_name(node, source_bytes)
    if name is None:
        return None

    kind = "function"
    if parent_symbol:
        qualified_name = f"{parent_symbol.name}.{name}"
        kind = "method"
    else:
        qualified_name = name

    # Signature: use the full declaration statement (lexical_declaration parent)
    # to capture export/const keywords. #837: the SAME span rule as the binding
    # channel (`_js_binding_span_node`): the declaration when it holds one
    # declarator, this declarator when it holds several, so `f` in
    # `const f = () => 1, g = ...` records `f = () => 1` and not `g`'s body.
    sig_node = _js_binding_span_node(node)
    # Walk up through export_statement wrapper if present
    if sig_node is not node and sig_node.parent and sig_node.parent.type == "export_statement":
        sig_node = sig_node.parent

    signature = _bound_function_signature(
        sig_node, node.child_by_field_name("value"), spec, source_bytes
    )

    # Docstring: look for preceding comment on the declaration statement
    doc_node = sig_node
    docstring = _extract_docstring(doc_node, spec, source_bytes)

    # Content hash covers the full declaration
    start_byte = sig_node.start_byte
    end_byte = sig_node.end_byte
    symbol_bytes = source_bytes[start_byte:end_byte]
    c_hash = compute_content_hash(symbol_bytes)

    return Symbol(
        id=make_symbol_id(filename, qualified_name, kind),
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        signature=signature,
        docstring=docstring,
        parent=parent_symbol.id if parent_symbol else None,
        line=sig_node.start_point[0] + 1,
        end_line=sig_node.end_point[0] + 1,
        byte_offset=start_byte,
        byte_length=end_byte - start_byte,
        content_hash=c_hash,
    )


_JS_FUNCTION_SCOPE_TYPES = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",
    "arrow_function", "function_expression", "generator_function", "function",
    "class_body",
})


def _js_is_iife(fn_node) -> bool:
    """`(function () {...})()` / `(() => {...})()`: called where it is written."""
    up = fn_node.parent
    while up is not None and up.type == "parenthesized_expression":
        parse_budget.checkpoint()
        up = up.parent
    if up is None or up.type != "call_expression":
        return False
    callee = up.child_by_field_name("function")
    while callee is not None and callee.type == "parenthesized_expression":
        parse_budget.checkpoint()
        callee = callee.named_children[0] if callee.named_children else None
    return callee is not None and (callee.start_byte, callee.end_byte) == (
        fn_node.start_byte, fn_node.end_byte,
    )


def _js_at_module_scope(node) -> bool:
    """True when no function encloses ``node`` except immediately-invoked ones,
    the UMD and module-pattern wrappers whose body is module scope."""
    up = node.parent
    while up is not None:
        parse_budget.checkpoint()
        if up.type in _JS_FUNCTION_SCOPE_TYPES and not _js_is_iife(up):
            return False
        up = up.parent
    return True


class _AssignedMember(Symbol):
    """A symbol `_extract_member_assignment_function` made, until
    `_settle_assigned_members` decides whether it stays (L-263)."""


def _settle_assigned_members(symbols: list[Symbol]) -> list[Symbol]:
    """Drop an assignment symbol whose id a declaration already holds, and
    every repeat of one, then return plain symbols.

    `class Foo { bar(){} }` plus `Foo.prototype.bar = function(){}` would
    otherwise share `Foo.bar#method`, and disambiguation would renumber the
    declaration to `~1`: an existing id must never move because a later
    assignment names it. A repeat (`if (x) o.f = ...; else o.f = ...`) keeps
    the first, so no ordinal appears either.
    """
    taken = {s.id for s in symbols if not isinstance(s, _AssignedMember)}
    out: list[Symbol] = []
    for s in symbols:
        parse_budget.checkpoint()
        if not isinstance(s, _AssignedMember):
            out.append(s)
            continue
        if s.id in taken:
            continue
        taken.add(s.id)
        # `_AssignedMember` adds no fields, so the object becomes a plain
        # Symbol in place: no copy, and no attribute read by a computed name
        # for the parser's unread-field scan to lose track of (#757).
        s.__class__ = Symbol
        out.append(s)
    return out


def _extract_member_assignment_function(
    node, spec: LanguageSpec, source_bytes: bytes, filename: str, language: str
) -> Optional[Symbol]:
    """A function assigned to a member at module scope (L-263).

    CommonJS libraries define most of their API this way, and none of it was a
    symbol: express's `res.send = function send() {}` left `send` resolving to
    the npm import. Named as written, with `prototype` dropped:

    - `exports.f = ...` and `module.exports.f = ...` -> function `f`, the
      module's export;
    - `Foo.prototype.m = ...` -> method `Foo.m`;
    - `res.send = ...`, `a.b.c = ...` -> method `res.send`, `a.b.c`.

    Only a function, arrow or generator value counts, with a plain dotted
    key; `res['k'] = ...` and `o.h = make()` stay unnamed. A local inside a
    function is not a module symbol and is skipped (an IIFE wrapper is module
    scope). The span is the assignment statement, like `const f = () => {}`.
    """
    right = node.child_by_field_name("right")
    left = node.child_by_field_name("left")
    if right is None or right.type not in _VARIABLE_FUNCTION_TYPES:
        return None
    if left is None or left.type != "member_expression":
        return None
    parts: list[str] = []
    cur = left
    while cur is not None and cur.type == "member_expression":
        parse_budget.checkpoint()
        prop = cur.child_by_field_name("property")
        if prop is None or prop.type != "property_identifier":
            return None
        parts.append(source_bytes[prop.start_byte:prop.end_byte].decode("utf-8", "replace"))
        cur = cur.child_by_field_name("object")
    if cur is None or cur.type not in ("identifier", "this"):
        return None
    root = source_bytes[cur.start_byte:cur.end_byte].decode("utf-8", "replace")
    if root == "this":
        return None
    path = [root] + parts[::-1]
    if path == ["module", "exports"]:
        return None  # the default export is not a member
    if not _js_at_module_scope(node):
        return None

    if path[0] == "exports" and len(path) == 2:
        path, kind = path[1:], "function"
    elif path[:2] == ["module", "exports"] and len(path) == 3:
        path, kind = path[2:], "function"
    else:
        path = [p for i, p in enumerate(path) if not (p == "prototype" and 0 < i < len(path) - 1)]
        kind = "method"
    if kind == "method" and len(path) < 2:
        return None
    name = path[-1]
    qualified_name = ".".join(path)

    stmt = node.parent if node.parent is not None and node.parent.type == "expression_statement" else node
    signature = _bound_function_signature(stmt, right, spec, source_bytes)
    docstring = _extract_docstring(stmt, spec, source_bytes)
    body = source_bytes[stmt.start_byte:stmt.end_byte]
    return _AssignedMember(
        id=make_symbol_id(filename, qualified_name, kind),
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        signature=signature,
        docstring=docstring,
        parent=None,
        line=stmt.start_point[0] + 1,
        end_line=stmt.end_point[0] + 1,
        byte_offset=stmt.start_byte,
        byte_length=stmt.end_byte - stmt.start_byte,
        content_hash=compute_content_hash(body),
    )


def _extract_constants(
    node, spec: LanguageSpec, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every constant declared by one node.

    One declaration can bind several names -- `readonly A=1 B=2` in Bash, and the
    same shape in Go's `const ( ... )` block and Java's multi-declarator fields
    (#428). `_extract_constant` returns at most one symbol, so the languages that
    can bind N names route here instead; everything else delegates to it.
    """
    if node.type == "declaration_command" and language == "bash":
        return _extract_bash_constants(node, source_bytes, filename, language)
    if node.type == "const_declaration" and language == "go":
        return _extract_go_constants(node, source_bytes, filename, language)
    if node.type == "const_declaration" and language == "php":
        return _extract_php_constants(node, source_bytes, filename, language)
    if node.type == "field_declaration" and language == "java":
        return _extract_java_constants(node, source_bytes, filename, language)
    if language in _JS_BINDING_LANGUAGES and node.type in (
        "lexical_declaration",
        "variable_declaration",
    ):
        return _extract_js_bindings(node, source_bytes, filename, language, constants=True)

    single = _extract_constant(node, spec, source_bytes, filename, language)
    return [single] if single else []


def _declaration_symbol(
    name: str, decl_node, source_bytes: bytes, filename: str, language: str, kind: str
) -> Symbol:
    """One symbol of `kind`, named `name`, spanning the whole declaration.

    ⚠⚠ **The ONE builder for the declaration-shaped channels**, because it was
    about to be copied a fourth time. `_constant_symbol` (#428),
    `_field_symbol` (#735) and a variable builder (#741) differ in the kind
    string and in nothing else -- same span rule, same signature slice, same
    content hash -- and three transcriptions of one body is how the span rule
    drifts on the copy nobody re-reads. The wrappers below keep their own
    docstrings, because the RULES about ownership differ even though the
    construction does not.
    """
    sig = source_bytes[decl_node.start_byte:decl_node.end_byte].decode("utf-8", "replace").strip()
    return Symbol(
        id=make_symbol_id(filename, name, kind),
        file=filename,
        name=name,
        qualified_name=name,
        kind=kind,
        language=language,
        signature=sig[:200],
        line=decl_node.start_point[0] + 1,
        end_line=decl_node.end_point[0] + 1,
        byte_offset=decl_node.start_byte,
        byte_length=decl_node.end_byte - decl_node.start_byte,
        content_hash=compute_content_hash(source_bytes[decl_node.start_byte:decl_node.end_byte]),
    )


def _constant_symbol(
    name: str, decl_node, source_bytes: bytes, filename: str, language: str
) -> Symbol:
    """One constant symbol spanning the node it is handed.

    The N-name languages report the DECLARATION for every name they bind: it
    is what the reader opens, and sharing it keeps `byte_offset`/`byte_length`
    pointing at real source text rather than a synthesised range (#414's rule:
    an offset must address bytes that exist). ⚠ Go is the exception, and the
    reason is a node that exists: `const ( A = 1; B = 2 )` holds a `const_spec`
    per line, so Go hands the widest node addressing the name ALONE
    (`_go_binding_span_node`, #826) -- this docstring's old claim that no such
    node existed is what gave every grouped constant the block's bytes.
    """
    return _declaration_symbol(name, decl_node, source_bytes, filename, language, "constant")


def _field_symbol(
    name: str, decl_node, source_bytes: bytes, filename: str, language: str,
    kind: str = "field",
) -> Symbol:
    """One member symbol spanning its whole declaration.

    ⚠⚠ **`kind` is a parameter because the CHANNEL is not the kind.**
    `field_patterns` answers "this declaration binds N names and is not a
    symbol in its own right"; what those names ARE is the language's own word.
    Java calls them fields and PHP calls them properties, and `property` is the
    kind `PHP_SPEC` has declared since before #571 (#743).

    ⚠ The span is the DECLARATION, not the declarator, and that is deliberate:
    `private java.util.List<String> tags;` carries the type, which is the most
    useful thing about a field after its name, and the declarator node holds
    only `tags`. The N-name forms share the span for the reason `_constant_symbol`
    gives -- the declaration is what the reader opens, and a synthesised narrower
    range would not address bytes that exist (#414's rule).

    ⚠ `qualified_name` is the bare name here and is REPLACED at the call site,
    which is where `parent_symbol` exists. A field with no owner is #698's
    complaint in another language, so unlike `_constant_symbol` this one is
    never correct as it stands.
    """
    return _declaration_symbol(name, decl_node, source_bytes, filename, language, kind)


def _extract_variables(
    node, spec: LanguageSpec, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Declarations that bind N names to MUTABLE module-level state (#731).

    ⚠ A DISPATCHER for the reason `_extract_fields` gives: the node-type list
    belongs in the spec beside every other node-type list, so a second language
    joins the channel instead of growing a second copy of the rule.

    ⚠⚠ Two members, and they arrived on branches that could not see each other:
    Go's package-level `var` (#731) and JS/TS `let`/`var` (#741, #742). Each
    branch wrote its own copy of this function, and git merged BOTH definitions
    with no conflict -- valid Python in which the second silently replaces the
    first, so whichever merged last would have been the only language that
    worked. The two branches are unioned here, which is what both PRs said the
    resolution was.
    """
    if node.type == "var_declaration" and language == "go":
        return _extract_go_variables(node, source_bytes, filename, language)
    if language in _JS_BINDING_LANGUAGES and node.type in (
        "lexical_declaration",
        "variable_declaration",
    ):
        return _extract_js_bindings(node, source_bytes, filename, language, constants=False)
    return []


#: Parent node types at which a Go `var` declares PACKAGE-level state.
#:
#: ⚠⚠ **An ALLOWLIST, and the direction is the whole rule.** Go spells a LOCAL
#: `var` with the same `var_declaration` node type as a package-level one -- the
#: trap #735's Java fix did not have to face, because Java spells a local
#: `local_variable_declaration`. A denylist of local spellings fails OPEN: one
#: unlisted block form publishes a function-local as package state, which moves
#: every symbol count and dead-code grade that reads this index. An allowlist
#: fails CLOSED to the pre-fix status quo. #732 shipped the denylist version in
#: Kotlin and spent a review round undoing it.
#:
#: ⚠ One entry, because Go has one package scope: a declaration is package-level
#: exactly when the file itself holds it. Derived by asking the grammar, not by
#: reasoning about Go -- every local form nests through a `block` and a
#: `statement_list`, whatever the enclosing statement.
_GO_PACKAGE_LEVEL_PARENTS = frozenset({"source_file"})


def go_var_is_package_level(node) -> bool:
    """Is this `var_declaration` package state rather than a local?

    ⚠ A missing parent answers False. An orphaned node cannot be shown to be
    package-level, and the unprovable case belongs on the side that leaves the
    form unindexed -- the same UNKNOWN-is-not-True rule the product applies to
    `has_any()`.
    """
    parent = node.parent
    return parent is not None and parent.type in _GO_PACKAGE_LEVEL_PARENTS


def _go_var_spec_nodes(node):
    """Every `var_spec` a `var_declaration` holds, grouped or not.

    ⚠⚠ **Go nests the two grouped forms DIFFERENTLY, and this is where a binder
    copied from `_extract_go_constants` goes wrong.** A grouped `const ( ... )`
    holds its `const_spec` children directly under the declaration, so that
    function's one-level walk finds them all. A grouped `var ( ... )` wraps its
    specs in a `var_spec_list`, so the same walk finds NOTHING and every grouped
    variable is silently dropped. Asserted by
    `test_a_grouped_var_block_binds_every_name`.
    """
    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "var_spec":
            yield child
        elif child.type == "var_spec_list":
            for spec_node in child.children:
                parse_budget.checkpoint()
                if spec_node.type == "var_spec":
                    yield spec_node


_GO_BINDING_SPECS.update({
    "type_spec": ("type_declaration", _go_type_spec_nodes),
    "type_alias": ("type_declaration", _go_type_spec_nodes),
    "const_spec": ("const_declaration", _go_const_spec_nodes),
    "var_spec": ("var_declaration", _go_var_spec_nodes),
})


def _extract_go_variables(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Go package-level `var`, which binds N names through two nestings (#731).

    `http.DefaultClient` is one of these, and so is every sentinel error a
    package exports. `const` beside them has been indexed since #428 and `var`
    was not, because `const_declaration` is in `constant_patterns` and
    `var_declaration` was in no channel at all.

    ⚠ No naming heuristic, for `_extract_go_constants`' stated reason: `var` IS
    the declaration, so filtering on capitalisation would drop exactly the
    unexported package state that Go's own visibility rule spells in lowercase.
    """
    if not go_var_is_package_level(node):
        return []

    found: list[Symbol] = []
    for spec_node in _go_var_spec_nodes(node):
        parse_budget.checkpoint()
        for child in spec_node.children:
            # Names precede the `=`; the value side lives in an expression_list.
            # A spec with a type and no value (`var ErrNotFound error`) has no
            # `=` at all, and its type is a `type_identifier`, never an
            # `identifier`, so the same loop reads it correctly.
            parse_budget.checkpoint()
            if child.type == "=":
                break
            if child.type == "identifier":
                name = source_bytes[child.start_byte:child.end_byte].decode("utf-8", "replace")
                # ⚠ `var _ = mustCompile(...)` is Go's DISCARD, not a name: the
                # blank identifier cannot be referenced, several may sit in one
                # file, and each would be a symbol called `_` competing in every
                # ranking. The constant channel has the same hole for `const _ =
                # iota`, which is left alone here rather than fixed silently in
                # a change about `var` -- it is a real finding and has its own
                # issue (#763).
                if name == "_":
                    continue
                found.append(
                    _variable_symbol(name, _go_binding_span_node(spec_node), source_bytes, filename, language)
                )
    return found


def _variable_symbol(
    name: str, decl_node, source_bytes: bytes, filename: str, language: str
) -> Symbol:
    """One variable symbol spanning the node it is handed.

    `decl_node` is the DECLARATION for every language but Go, for the reason
    `_constant_symbol` gives. ⚠ Go hands the widest node that addresses the
    name ALONE (`_go_binding_span_node`, #826): the declaration when it holds
    one spec, the `var_spec` when a grouped block holds several. This
    docstring used to claim a grouped block "has no narrower node containing
    one name alone"; Go's grammar has one per line, and the claim gave every
    name in a block the block's bytes.

    ⚠ `qualified_name` is the bare name and stays that way, unlike
    `_field_symbol`'s: module-level state has no owner to qualify against, and
    inventing one would be the mirror of #698's missing owner.
    """
    sig = source_bytes[decl_node.start_byte:decl_node.end_byte].decode("utf-8", "replace").strip()
    return Symbol(
        id=make_symbol_id(filename, name, "variable"),
        file=filename,
        name=name,
        qualified_name=name,
        kind="variable",
        language=language,
        signature=sig[:200],
        line=decl_node.start_point[0] + 1,
        end_line=decl_node.end_point[0] + 1,
        byte_offset=decl_node.start_byte,
        byte_length=decl_node.end_byte - decl_node.start_byte,
        content_hash=compute_content_hash(source_bytes[decl_node.start_byte:decl_node.end_byte]),
    )


def _extract_fields(
    node, spec: LanguageSpec, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Declarations that bind N names and are not symbols in their own right (#735).

    ⚠ One member today. It is a DISPATCHER rather than a branch in `_walk_tree`
    so that the node-type list lives in the spec beside every other node-type
    list, and so the next language inherits the channel instead of growing a
    second copy of the rule -- #731 (Go `var_spec`) is the same shape waiting.
    """
    if node.type == "field_declaration" and language == "java":
        return _extract_java_fields(node, source_bytes, filename, language)
    if node.type == "property_declaration" and language == "php":
        return _extract_php_properties(node, source_bytes, filename, language)
    if node.type == "field_declaration" and language in _CPP_FIELD_LANGUAGES:
        return _extract_cpp_fields(node, source_bytes, filename, language)
    # ⚠ Gated on the SPEC's `field_patterns` by the caller, deliberately NOT on
    # `_JS_CLASS_FIELD_NODE_TYPES`: that set is #571's walker switch, and
    # `test_fix_renames_and_never_removes` empties it to reproduce the pre-#571
    # walk. Reading it here would make that emulation delete fields too.
    if language in _JS_BINDING_LANGUAGES and node.type in ("field_definition", "public_field_definition"):
        return _extract_js_class_field(node, source_bytes, filename, language)
    # ⚠⚠ Dart and GDScript spell a member and a LOCAL with the same node type,
    # so each is gated on what encloses it. `_walk_tree` cannot supply that --
    # its `parent_symbol` is the nearest SYMBOL, which inside a method body is
    # the method -- and the grammar can: a member is a direct child of a class
    # body. Asking the node its own ancestry keeps the two languages out of the
    # locality-predicate business #732 and #776 both paid for.
    if language == "dart" and node.type == "declaration":
        if not _dart_member_has_an_owner(node, spec):
            return []
        return _extract_dart_members(node, source_bytes, filename, language)
    if language == "dart" and node.type == "representation_declaration":
        return _extract_dart_representation(node, source_bytes, filename, language)
    if language == "gdscript" and node.type == "variable_statement":
        if node.parent is None or node.parent.type != "class_body":
            return []
        return [
            _field_symbol(name, node, source_bytes, filename, language)
            for name in _gdscript_statement_names(node, source_bytes)
        ]
    if language == "ruby" and node.type in ("assignment", "call"):
        return _extract_ruby_members(node, source_bytes, filename, language)
    if language == "rust" and node.type == "field_declaration":
        return _extract_rust_fields(node, source_bytes, filename, language)
    return []


#: What may hold a Rust data member: a struct or a union, never an enum
#: variant. All three spell their body `field_declaration_list`.
_RUST_FIELD_HOLDERS = frozenset({"struct_item", "union_item"})


def _extract_rust_fields(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """A named field of a Rust struct or union (#786).

    ⚠⚠ **The oracle had to be taught this BEFORE the extractor could emit it.**
    `fidelity.rust.extra` gates at 0 and is computed by NAME over every symbol
    we emit with no kind filter, and `syn` carried no `field` def at all -- so
    emitting fields would have failed the fast tier on CORRECT extraction. The
    alternative, exempting the kind, ships the extraction unscored in both
    directions, which is the macro ceiling the harness already lives with and
    should not acquire a second instance of.

    ⚠⚠ **An enum VARIANT holds a `field_declaration_list` exactly as a struct
    does**, so a channel gated on the node type alone adopts `B { inner: u8 }`'s
    `inner` as a member of the enum. The holder's OWNER is the discriminator,
    and variants stay out because the oracle omits variants themselves --
    indexing a variant's fields while the variant is absent is a half-answer.

    ⚠ A TUPLE struct needs no exclusion: its members are an
    `ordered_field_declaration_list` carrying no `field_identifier`, so there
    is no name to read. `syn` reports `ident: None` for the same reason, which
    is why both sides agree without either being told to.

    ⚠ `pub limit: u8` carries a `visibility_modifier` the private form does
    not, so the name is found by node TYPE rather than by position.
    """
    holder = node.parent
    if holder is None or holder.type != "field_declaration_list":
        return []
    owner = holder.parent
    if owner is None or owner.type not in _RUST_FIELD_HOLDERS:
        return []
    source = ByteSlicedSource(source_bytes)
    return [
        _field_symbol(
            source[c.start_byte:c.end_byte], node, source_bytes, filename, language
        )
        for c in node.children
        if c.type == "field_identifier"
    ]




def _dart_member_has_an_owner(node, spec: LanguageSpec) -> bool:
    """Is this `declaration` a member of something that HAS a symbol?

    ⚠⚠ **The body type alone is not the question, and taking it for the
    question published a member with no owner.** An `extension type Meters(int
    v) { static const int CAP = 1; }` holds a `class_body` like a class does,
    but `extension_type_declaration` is in no spec's `container_node_types`, so
    nothing stands above it to be the parent -- `CAP` came out bare, which is
    #698's complaint and #788's whole subject one language later.

    ⚠ So the holder's OWNER is asked of `DART_SPEC.container_node_types`, the
    list that already decides what `_walk_tree` will have a parent symbol for.
    Reproducing that list here would be a second copy of the same rule, which
    is the mechanism this project keeps paying for.

    ⚠⚠ **No second list.** The first draft kept `_DART_MEMBER_HOLDERS`, the
    body node types a member may sit in, beside `container_node_types`; its
    own comment said a third body type should make it computed, the third
    (`enum_body`, #820) arrived, and the set was listed again with the
    comment renumbered -- review caught that (Standing lesson 08-19). So the
    question is asked of the container list ALONE: is the member's holder a
    direct child of a node in it? A container added to the spec without a
    matching entry anywhere cannot withhold its data, because there is
    nowhere for it to be missing from; the ratchet in
    `tests/test_a_dart_extension_type_and_enum_own_their_members.py` samples
    every container in the list.

    ⚠ NOT the container's `body` FIELD, which was the first replacement: a
    `mixin_declaration` holds its `class_body` with no field name at all
    (measured), so that rule withheld every mixin member. The grammar gives a
    `declaration` no other direct-child-of-a-container position to sit in.
    """
    holder = node.parent
    if holder is None:
        return False
    owner = holder.parent
    return owner is not None and owner.type in spec.container_node_types


def _extract_dart_representation(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """The representation of a Dart `extension type` is a `field` it owns (#819).

    `extension type Meters(int v)` binds `v` as the type's only state, read by
    every member, and the grammar gives it no `declaration` node -- a
    `representation_declaration` with `type` and `name` fields, a direct child
    of the declaration. Decided rather than left absent, because a wrapper
    type whose one field is missing reports no state at all.
    """
    if node.parent is None or node.parent.type != "extension_type_declaration":
        return []
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return []
    name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
    return [_field_symbol(name, node, source_bytes, filename, language)]


def _gdscript_statement_names(node, source_bytes: bytes) -> list[str]:
    """The name a GDScript `var` statement binds.

    The grammar gives it as a `name` child. ⚠ GDScript has no multi-declarator
    form, so this is one name per statement -- stated rather than assumed,
    because every other language in this family needed the plural.
    """
    source = ByteSlicedSource(source_bytes)
    return [
        source[c.start_byte:c.end_byte]
        for c in node.children
        if c.type == "name"
    ]


#: The specs whose grammar spells a data member `field_declaration`.
#:
#: ⚠ `arduino` carries its own copy of `CPP_SPEC`, and a fix applied to one spec
#: reaches half the product (#698). ⚠⚠ `c` is the THIRD copy and was left out
#: of this set for its whole life, so a C struct indexed as a bare name while
#: the same bytes in a `.cpp` file indexed every member (#797, #825). ⚠ NOT the
#: same set as `_walk_tree`'s `is_cpp`: that one also gates namespaces, the
#: `declaration` filter and class-scope depth, none of which C has.
_CPP_FIELD_LANGUAGES = frozenset({"c", "cpp", "arduino"})

def _cpp_anonymous_container(type_node) -> bool:
    return (
        type_node is not None
        and _is_cpp_type_container(type_node)
        and type_node.child_by_field_name("name") is None
    )


def _cpp_typedef_of_anonymous_type(node) -> bool:
    """`typedef struct { ... } Name;`, where `Name` is the only name there is."""
    return node.type == "type_definition" and _cpp_anonymous_container(
        node.child_by_field_name("type")
    )


#: What may hold an anonymous struct, union or class so that its members have
#: an owner: a member declaration (the declarator, or the enclosing class for
#: an anonymous union) and a typedef (its name).
#:
#: ⚠ An ALLOWLIST. Anything else -- a file-scope or function-local
#: `declaration` today, a form nobody probed tomorrow -- withholds the fields.
_CPP_ANONYMOUS_TYPE_OWNERS = frozenset({"field_declaration", "type_definition"})


def _cpp_member_has_an_owner(node) -> bool:
    """Does the type this `field_declaration` sits in have a symbol to own it?

    A NAMED struct, union or class always does. An anonymous one does only
    where `_CPP_ANONYMOUS_TYPE_OWNERS` says something stands in for its name.

    ⚠⚠ **Asked UP THE WHOLE CHAIN, never of the immediate holder alone.** A
    nested anonymous struct's holder is a member declaration, which is on the
    allowlist -- and that member may itself sit in an anonymous struct nothing
    owns. The one-level version published a method-local's `deep` as `K.deep`
    and a file-scope one as a bare name, the two shapes the guard was written
    to stop, one nesting level down.
    """
    while True:
        parse_budget.checkpoint()
        body = node.parent
        container = body.parent if body is not None else None
        if container is None or not _cpp_anonymous_container(container):
            return True
        holder = container.parent
        if holder is None or holder.type not in _CPP_ANONYMOUS_TYPE_OWNERS:
            return False
        if holder.type == "type_definition":
            return True
        # A member declaration: it stands in for the name only if IT is owned.
        node = holder


def _cpp_field_holds_an_anonymous_type(node, language: str) -> bool:
    """Is this member's type a struct, union or class spelled in place with no
    name of its own?"""
    if language not in _CPP_FIELD_LANGUAGES or node.type != "field_declaration":
        return False
    return _cpp_anonymous_container(node.child_by_field_name("type"))


def _cpp_declarator_name(declarator, source_bytes: bytes) -> Optional[str]:
    """The `field_identifier` a data-member declarator binds, or None."""
    node = _cpp_declarator_leaf(declarator)
    if node.type != "field_identifier":
        return None
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _extract_cpp_fields(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every C++ data member, N declarators per node (#755).

    ⚠⚠ **The grammar spells a data member and a member function prototype
    with ONE node type**, told apart by a `function_declarator`.
    `symbol_node_types` claims `field_declaration` for functions, so everything
    that path declined -- every data member -- had no channel to fall to: #735
    in a second language family.

    ⚠⚠ **Both channels ask `_cpp_declarator_is_function`, per DECLARATOR.**
    A second answer to "is this a function?" emits a prototype twice or
    publishes a function as data, and the first draft did the latter: it gated
    the NODE on its first declarator, then unwrapped every declarator's
    `function_declarator` to a name, so `int x, f();` published `f` as a field
    under a docstring that said it was absent. ⚠ The method channel names a
    declaration's first declarator only, so a function in a LATER position
    (`f` there) is absent. A data member in any position is a field.

    ⚠ No scope gate: C++ spells a local `declaration`, a different node type.
    `test_cpp_data_members.py` asserts it rather than trusting it (#732).
    """
    names = [
        _cpp_declarator_name(child, source_bytes)
        for child in node.children_by_field_name("declarator")
        if not _cpp_declarator_is_function(child)
    ]
    return [
        _field_symbol(name, node, source_bytes, filename, language)
        for name in names
        if name
    ]




#: Values that make a class field a callable member.
_JS_FUNCTION_VALUE_TYPES = frozenset({
    "arrow_function",
    "function_expression",
    "generator_function",
})


def _js_class_declares_method(class_body, name: str, source_bytes: bytes) -> bool:
    """Does this class body declare a real method called `name`?"""
    if class_body is None:
        return False
    for member in class_body.named_children:
        parse_budget.checkpoint()
        if member.type not in ("method_definition", "abstract_method_signature", "method_signature"):
            continue
        member_name = member.child_by_field_name("name")
        if member_name is not None and (
            source_bytes[member_name.start_byte:member_name.end_byte].decode("utf-8", errors="replace")
            == name
        ):
            return True
    return False


def _extract_js_class_field(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """A JS, TS or TSX class field (#781).

    `tally = 0;` in a class body yielded no symbol, so a class read as
    methods-only and a React class component lost every arrow-function handler.
    Class state is indexed by the owner's 2026-09-19 ruling (#784).

    - A field whose VALUE is a function is a `method`, the way a module-level
      `const f = () => {}` is a `function` and not a `constant`.
    - A TypeScript `readonly` field is a `constant`: the language says so.
      JavaScript has no immutable field, so no JS field is one.
    - Anything else is a `field`.

    ⚠⚠ **A function field that SHADOWS a real method is a `field`.** As a
    second `method` of that name it would take a `~2` ordinal and push the real
    method's published id to `~1`; review measured exactly that on NestJS
    (`use#method` became `use#method~1`). A class's declared method keeps its
    id, and the field beside it is still found, under `#field`.

    ⚠ The two grammars disagree on the name's field name (`property` in JS,
    `name` in TS and TSX), the same trap `_js_field_scope` records. A COMPUTED
    key (`['k'] = 1`) is an expression, not a name, and yields nothing.

    ⚠ What the field HOLDS is walked separately and attributed to the field,
    never to the class (`_js_field_scope`, #571). This only names the member.
    """
    name_node = node.child_by_field_name("property") or node.child_by_field_name("name")
    if name_node is None or name_node.type not in (
        "property_identifier",
        "private_property_identifier",
    ):
        return []
    name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="replace")
    value = node.child_by_field_name("value")
    if (
        value is not None
        and value.type in _JS_FUNCTION_VALUE_TYPES
        and not _js_class_declares_method(node.parent, name, source_bytes)
    ):
        kind = "method"
    elif any(child.type == "readonly" for child in node.children):
        kind = "constant"
    else:
        kind = "field"
    sym = _field_symbol(name, node, source_bytes, filename, language, kind)
    # By value, not by kind: a function field that shadows a real method is
    # published as a field (#781) and still binds a function.
    if value is not None and value.type in _JS_FUNCTION_VALUE_TYPES:
        header = _bound_function_header(node, value, source_bytes)
        if header is not None:
            sym.signature = header
    return [sym]


#: The grammars with parameter properties. JavaScript has none.
_TS_PARAMETER_PROPERTY_LANGUAGES = frozenset({"typescript", "tsx"})

#: How the TS grammars spell a constructor parameter.
_TS_PARAMETER_NODE_TYPES = frozenset({"required_parameter", "optional_parameter"})

#: The modifiers that make a constructor parameter a member. A parameter with
#: none of them is an ordinary parameter.
_TS_PARAMETER_PROPERTY_MODIFIERS = frozenset({"accessibility_modifier", "readonly", "override_modifier"})


def _ts_parameter_property(
    node, parent_symbol: Optional[Symbol], symbols: list, source_bytes: bytes,
    filename: str, language: str,
) -> Optional[Symbol]:
    """The class member a TypeScript constructor parameter property declares (#802).

    Kind by #781's rule: `readonly` is a `constant`, anything else a `field`.
    The span is the parameter, which carries the modifiers and the type.

    ⚠⚠ **The owner is the CLASS, read off the constructor symbol's parent.**
    `parent_symbol` is the constructor method; its parent is the class, which
    is already in `symbols` (a class declaration, or a bound class expression,
    #803). If it is not there the member is withheld: a member with no owner
    is #698's defect.

    ⚠ Two questions, because the modifier alone is not enough: the grammar
    parses `m(private a)`, `function f(private a)` and an object literal's
    `constructor(private a)`, all of which TypeScript rejects. The parameter's
    own node must belong to a METHOD (inside the constructor body the walk's
    parent is still the constructor, so an arrow's parameter would otherwise
    pass), and that method must be `<owner>.constructor`, the class's own
    member.
    """
    if not any(c.type in _TS_PARAMETER_PROPERTY_MODIFIERS for c in node.children):
        return None
    params = node.parent
    method = params.parent if params is not None and params.type == "formal_parameters" else None
    if method is None or method.type != "method_definition":
        return None
    # `static constructor(...)` is an ordinary static method, not the
    # constructor (review round 1).
    if any(c.type == "static" for c in method.children):
        return None
    if parent_symbol is None or parent_symbol.parent is None:
        return None
    owner = next((s for s in reversed(symbols) if s.id == parent_symbol.parent), None)
    if owner is None or owner.kind != "class":
        return None
    # ⚠ The constructor must be the owner's OWN member. A class expression in
    # a field initializer (`static Inner = class { constructor(private a) }`)
    # has no class symbol, so its constructor is `Outer.Inner.constructor`
    # parented to `Outer`, and reading the parent alone published `Outer.a`.
    if parent_symbol.qualified_name != f"{owner.qualified_name}.constructor":
        return None
    name_node = node.child_by_field_name("pattern")
    if name_node is None or name_node.type != "identifier":
        return None
    name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="replace")
    kind = "constant" if any(c.type == "readonly" for c in node.children) else "field"
    member = _field_symbol(name, node, source_bytes, filename, language, kind)
    member.qualified_name = f"{owner.qualified_name}.{name}"
    member.id = make_symbol_id(filename, member.qualified_name, kind)
    member.parent = owner.id
    return member


# ---------------------------------------------------------------------------
# JS/TS/TSX binding declarations (#741, #742)
# ---------------------------------------------------------------------------

#: The three specs that route a binding declaration here. Vue and Svelte parse
#: their script blocks in their OWN extractors (`_parse_vue_symbols`,
#: `_parse_svelte_symbols`) and are deliberately absent -- they make their own
#: kind decisions about reactive state and props, and the same wrong-kind
#: question there is filed separately.
_JS_BINDING_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})

#: Parent node types at which a binding declares MODULE-LEVEL state.
#:
#: ⚠⚠ **An ALLOWLIST, and the direction is the rule.** A denylist of local
#: spellings fails OPEN -- one unlisted block form publishes a function-local
#: as module state, which moves every published symbol count and dead-code
#: grade -- while an allowlist fails CLOSED to the pre-fix status quo for an
#: unlisted member position. #732 shipped the denylist version in Kotlin and
#: spent a review round undoing it; this set was derived by asking the grammar
#: for the parent of a binding in every scope JS and TS can spell.
#:
#: ⚠ `program` is a plain file-scope declaration, `export_statement` is
#: `export const`/`let`/`var`, and `ambient_declaration` is TypeScript's
#: `declare const` / `declare var`.
_JS_BINDING_MEMBER_PARENTS = frozenset({
    "program",
    "export_statement",
    "ambient_declaration",
})

#: Node types whose `statement_block` body is still module level.
#:
#: ⚠⚠ **A TypeScript namespace body is a `statement_block` -- the SAME node
#: type as a function body, an `if` body and a class static block** -- so the
#: direct parent cannot separate them and the grandparent decides.
#: `internal_module` is `namespace NS { ... }`, `module` is
#: `declare module "m" { ... }`, `ambient_declaration` is `declare global`.
_JS_BINDING_MEMBER_BLOCK_OWNERS = frozenset({
    "internal_module",
    "module",
    "ambient_declaration",
})


def js_binding_is_member(node) -> bool:
    """Does this binding declare module-level state rather than a local?

    ⚠⚠ **The scope gate in `_walk_tree` cannot answer this, which is why the
    node's own parent is asked.** That gate is `parent_symbol is None`, and a
    bare block, an `if` body, a `for` body and a `switch` case are not symbols
    -- so at file scope `if (x) { const BLOCKY = 1; }` published a
    block-scoped local as a module constant, and #742's `var` half would have
    added two more spellings of the same leak. It is #732's round-3 defect in
    Kotlin, in the clause one `if` above it.
    """
    parent = node.parent
    if parent is None:
        return False
    if parent.type in _JS_BINDING_MEMBER_PARENTS:
        return True
    if parent.type == "statement_block":
        owner = parent.parent
        return owner is not None and owner.type in _JS_BINDING_MEMBER_BLOCK_OWNERS
    return False


def js_binding_is_constant(node) -> bool:
    """Does this binding belong to the CONSTANT channel? (#741, #742)

    ⚠⚠ THE ONE ANSWER, asked by both channels. `lexical_declaration` is in the
    JS specs' `constant_patterns` AND their `variable_patterns`, and
    `_walk_tree` runs the two independently on the same node rather than as an
    `elif`; two channels deciding separately emit one `const` twice. #735's
    Java split and #732's Kotlin one are the same trap, and their lesson is
    that the rule is MOVED rather than copied.

    ⚠⚠ **The keyword is a NAMED FIELD, which is the authority here.** The
    grammar gives `lexical_declaration` a `kind` field holding `const` or
    `let`, so this needs no scan of anonymous children and no name heuristic --
    and a heuristic is what the reported defect invites, since `let
    MUTABLE_CAP = 5` and `const config = {}` are each wrong under one.

    ⚠ `variable_declaration` is `var` and is never a constant. A missing `kind`
    field answers False: claiming an immutability the source does not state is
    the defect (#741), where the opposite error only under-promises.
    """
    if node.type != "lexical_declaration":
        return False
    kind = node.child_by_field_name("kind")
    return kind is not None and kind.type == "const"


#: The two pattern node types a binding declaration's `name` field can be.
_JS_BINDING_PATTERN_TYPES = frozenset({"object_pattern", "array_pattern"})

#: Node types that ARE a bound name. `shorthand_property_identifier_pattern` is
#: the `{ a }` spelling and `identifier` covers every other leaf.
_JS_BINDING_NAME_TYPES = frozenset({"identifier", "shorthand_property_identifier_pattern"})

#: ⚠⚠ The bound side of a two-sided pattern node, BY FIELD. `pair_pattern`'s
#: other side is a `property_identifier` -- a key on the right-hand object,
#: bound to nothing -- and the default expressions of the two assignment forms
#: are arbitrary code. Reading the field is what keeps `{ a: renamed }` from
#: publishing `a` and `{ a = fallback }` from publishing `fallback`.
_JS_BINDING_PATTERN_VALUE_FIELDS = {
    "pair_pattern": "value",
    "object_assignment_pattern": "left",
    "assignment_pattern": "left",
}

#: A pattern nests without limit in the grammar and never deeply in real code.
#: The cap is a stack guard, not a rule about JavaScript.
_MAX_BINDING_PATTERN_DEPTH = 32


def _js_binding_pattern_names(node, source_bytes: bytes, depth: int = 0) -> list[str]:
    """Every name one binding target binds, walking nested patterns (#751).

    ⚠⚠ **An ALLOWLIST, so an unrecognised node type binds nothing.** The
    alternative -- collect every `identifier` under the pattern -- publishes
    `a` for `const { a: renamed }` and for `const { a: { b } }`, where `a` names
    a property of the right-hand object and is bound to no declaration. An
    absence is visible as a missing search result; a fabricated symbol is not,
    and #741's member gate took the same direction for the same reason.

    ⚠ A plain `identifier` enters here too, so the common case and the pattern
    case are ONE path rather than a branch that has to stay in step.
    """
    parse_budget.checkpoint()
    if depth > _MAX_BINDING_PATTERN_DEPTH:
        return []
    node_type = node.type
    if node_type in _JS_BINDING_NAME_TYPES:
        return [source_bytes[node.start_byte:node.end_byte].decode("utf-8", "replace")]
    field = _JS_BINDING_PATTERN_VALUE_FIELDS.get(node_type)
    if field is not None:
        inner = node.child_by_field_name(field)
        return [] if inner is None else _js_binding_pattern_names(inner, source_bytes, depth + 1)
    if node_type == "rest_pattern":
        named = [c for c in node.children if c.is_named]
        if not named:
            return []
        return _js_binding_pattern_names(named[0], source_bytes, depth + 1)
    if node_type in _JS_BINDING_PATTERN_TYPES:
        names: list[str] = []
        for child in node.children:
            parse_budget.checkpoint()
            if child.is_named:
                names.extend(_js_binding_pattern_names(child, source_bytes, depth + 1))
        return names
    return []


def _js_declarator_names(node, source_bytes: bytes) -> list[str]:
    """Every name one JS binding declaration binds, in source order.

    ⚠⚠ `const A = 1, B = 2;` is ONE node and TWO declarations, and the old
    branch `return`ed on the first declarator -- so `B` was dropped in silence.
    Every other N-name language got this in #428 (Go, Bash, PHP, Java) and
    Java's fields again in #735; JS was in neither change.

    ⚠ A function-valued declarator is DECLINED here, on both channels:
    `_extract_variable_function` owns `const fn = () => {}` and emits it as a
    `function`, so binding it again would give one declaration two symbols
    under two kinds.

    ⚠⚠ A destructuring pattern (`const { a, b } = obj`) was declined too, for
    the whole life of this function, because the declarator's `name` is an
    `object_pattern` rather than an `identifier` -- so a file whose exports were
    all destructured indexed with none of them (#751). `_js_binding_pattern_names`
    is the recursive walk that closes it, and it is a SHARED helper: the Vue and
    Svelte extractors ask it too, because a per-extractor copy is how the same
    gap returns in a language nobody re-tested (#752).
    """
    return [name for name, _ in _js_declarator_bindings(node, source_bytes)]


def _js_declarator_bindings(node, source_bytes: bytes) -> list[tuple[str, Any]]:
    """Every (name, declarator) pair one JS binding declaration binds (#837).

    The declarator is kept beside the name because the SPAN is the
    declarator's when the declaration holds several (`_js_binding_span_node`);
    `_js_declarator_names` derives from this so Vue and Svelte keep their API.
    """
    pairs: list[tuple[str, Any]] = []
    for declarator in node.children:
        parse_budget.checkpoint()
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        if name_node is None:
            continue
        if _js_value_is_a_function(declarator):
            continue
        pairs.extend(
            (name, declarator) for name in _js_binding_pattern_names(name_node, source_bytes)
        )
    return pairs


def _js_binding_span_node(declarator):
    """The widest node that addresses this JS/TS binding's name ALONE (#837).

    The declaration (`let x = 1;`, keyword included, which is what every
    existing index records) when it holds ONE `variable_declarator`, and the
    declarator itself (`y = 2`) when it holds several. `_go_binding_span_node`
    (#826) is the same rule for Go, and like it this is ONE function asked
    by both JS channels -- the bindings and the `const f = () => ...`
    function expressions -- so the two cannot answer differently.

    ⚠ A destructuring pattern is ONE declarator however many names it binds
    (`const { a, b } = o`), so its names share the declaration's span: the
    rule, as for Go's `const D, E = 5, 6`, never a synthesised range (#414).
    ⚠ Java's `int a, b;` stays on its declaration (#823: a Java declarator
    does not carry the type); a JS declarator carries the initializer, which
    is what a reader opens.
    ⚠ The `export` wrapper is NOT this function's: the binding channel keeps
    it out of the span and the function-expression channel walks up into it
    for a single declarator, each as it did before (measured in review; the
    asymmetry predates this rule and is not changed by it).
    """
    decl = declarator.parent
    if decl is None or decl.type not in ("lexical_declaration", "variable_declaration"):
        return declarator
    # "Is this the declaration's ONLY declarator?" asked of the declarator's
    # named neighbours, never by listing the declaration's children: that list
    # is built once per name, so a declaration binding N names cost N^2 and an
    # 8,000-name one ran past the parse budget and dropped the file (L-467).
    return decl if not (_js_sibling_declarator(declarator, "prev")
                        or _js_sibling_declarator(declarator, "next")) else declarator


def _js_sibling_declarator(node, direction: str) -> bool:
    """Any `variable_declarator` before or after `node` in its declaration.

    Every other named sibling (a comment, an ERROR node from a parse error)
    is skipped, so a broken declarator between two names cannot make each
    look like the only one. On well-formed input the first named sibling is
    already a declarator or the end, so this stays constant time per name.
    """
    forward = direction != "prev"
    sib = node.next_named_sibling if forward else node.prev_named_sibling
    while sib is not None and sib.type != "variable_declarator":
        parse_budget.checkpoint()
        sib = sib.next_named_sibling if forward else sib.prev_named_sibling
    return sib is not None


def _extract_js_bindings(
    node, source_bytes: bytes, filename: str, language: str, *, constants: bool
) -> list[Symbol]:
    """One JS/TS binding declaration, for whichever channel asked.

    ⚠ Both channels enter HERE, with the same predicate and the same locality
    rule, and differ only in which side of `js_binding_is_constant` they keep.
    A `const` reaching the variable channel returns nothing and a `let`
    reaching the constant channel returns nothing, which is what makes the
    split disjoint rather than a race between two transcriptions.
    """
    if js_binding_is_constant(node) is not constants:
        return []
    if not js_binding_is_member(node):
        return []
    kind = "constant" if constants else "variable"
    # #837: the span is the declarator's when the declaration holds several.
    # #803: a declarator whose value is a class expression declares a CLASS,
    # emitted by `_walk_tree` at the `class` node, never a binding beside it.
    return [
        _declaration_symbol(
            name, _js_binding_span_node(declarator), source_bytes, filename, language, kind
        )
        for name, declarator in _js_declarator_bindings(node, source_bytes)
        if not _js_declarator_holds_a_class(declarator)
    ]


def _js_declarator_holds_a_class(declarator) -> bool:
    """Is this declarator's value a class expression the walk will emit as a
    class, wrappers seen through?

    ⚠ It must agree with `_js_class_expression_binder`, which binds only an
    IDENTIFIER name: `const {X} = class {}` emits no class, so its binding
    stays (review round 2).
    """
    name = declarator.child_by_field_name("name")
    if name is None or name.type != "identifier":
        return False
    return _js_value_is_a_class(declarator.child_by_field_name("value"))


def _js_value_is_a_class(value) -> bool:
    """Is this expression a class expression, wrappers (`(...)`, `as`,
    `satisfies`, `!`, `<T>`) seen through? Shared by every site that asks, so
    a parenthesised class is a class at all of them (#861 review round 3)."""
    while value is not None and value.type in _JS_EXPRESSION_WRAPPERS:
        parse_budget.checkpoint()
        value = next(
            (c for c in value.named_children if c.type == "class" or c.type in _JS_EXPRESSION_WRAPPERS),
            None,
        )
    return value is not None and value.type == "class"


def _extract_php_properties(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every PHP class property one declaration binds (#743).

    ⚠⚠ **The name is TWO levels down and that is the whole defect.**
    `PHP_SPEC` named this node type in `symbol_node_types` with
    `name_fields["property_declaration"] = "name"`, and the grammar sets no
    `name` field on it: the named children are the modifiers and one
    `property_element` per bound name, each of which carries the `name` field.
    A `name_fields` entry pointing at a field the grammar does not produce
    resolves to nothing and the symbol is dropped in silence -- #712's shape
    one indirection down, and the reason `property` sat in `KIND_ORDER` as a
    declared-and-dead kind until Kotlin became its first live emitter (#732).

    ⚠ **The `$` is not part of the name.** `variable_name` spells `$prop` and
    its `name` child spells `prop`, which is what `$this->prop` writes and what
    a reader searches for. Taking the outer node would index every PHP property
    under a name nothing references.
    """
    found: list[Symbol] = []
    for element in node.children:
        parse_budget.checkpoint()
        if element.type != "property_element":
            continue
        variable = element.child_by_field_name("name")
        if variable is None:
            continue
        # `variable_name` wraps the bare `name`; fall back to the wrapper's own
        # text only if the grammar stops nesting it, minus the sigil.
        name_node = next((c for c in variable.children if c.type == "name"), None)
        if name_node is not None:
            name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
        else:
            name = source_bytes[variable.start_byte:variable.end_byte].decode(
                "utf-8", "replace"
            ).lstrip("$")
        found.append(
            _field_symbol(name, node, source_bytes, filename, language, kind="property")
        )
    return found


def _extract_go_constants(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Go `const`, which binds N names through two nestings at once (#428).

    `const_declaration` holds one `const_spec` for a single declaration and one
    per line inside a `const ( ... )` block, and a spec itself can bind several
    names (`const D, E = 1, 2`). Both are walked, so a grouped block of 935
    constants yields 935 symbols rather than one.

    ⚠ No naming heuristic. Python needs `name.isupper()` because an assignment
    is a constant only by convention; `const` IS the declaration, so filtering
    on case here would silently drop Go's unexported constants -- lowercase by
    the language's own visibility rule, not by accident.
    """
    found: list[Symbol] = []
    for spec_node in node.children:
        parse_budget.checkpoint()
        if spec_node.type != "const_spec":
            continue
        for child in spec_node.children:
            # Names precede the `=`; the value side lives in an expression_list.
            parse_budget.checkpoint()
            if child.type == "=":
                break
            if child.type == "identifier":
                name = source_bytes[child.start_byte:child.end_byte].decode("utf-8", "replace")
                found.append(
                    _constant_symbol(name, _go_binding_span_node(spec_node), source_bytes, filename, language)
                )
    return found


def _extract_php_constants(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """PHP `const A = 1, B = 2;` -- one `const_element` per bound name (#428)."""
    found: list[Symbol] = []
    for element in node.children:
        parse_budget.checkpoint()
        if element.type != "const_element":
            continue
        name_node = _first_named_child(element)
        if name_node is None or name_node.type != "name":
            continue
        name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
        found.append(_constant_symbol(name, node, source_bytes, filename, language))
    return found


def java_field_is_constant(node) -> bool:
    """Does this Java `field_declaration` belong to the CONSTANT channel? (#428, #735)

    ⚠⚠ THE ONE ANSWER, asked by both channels. `field_declaration` is in
    `JAVA_SPEC.constant_patterns` AND in its `field_patterns`, and `_walk_tree`
    runs the two independently on the same node rather than as an `elif`. Two
    channels deciding separately emit `static final int MAX` twice -- once as a
    constant, once as a field. This predicate is what makes the split disjoint:
    the constant channel extracts when it answers True and the field channel
    declines when it does. #732 is the same trap in Kotlin, and its lesson is
    that the rule must be MOVED rather than copied -- a second transcription of
    "both modifiers" works on the day it is written and drifts into a gap or a
    double-emit later.

    ⚠ **Both modifiers are required, and that is the whole discriminator.** A
    bare `final int x` is per-instance and a bare `static int x` is mutable
    shared state; neither is a constant, and admitting either would put ordinary
    fields into `kind="constant"` for every Java class in an index. Those two
    are also the shapes a careless field fix drops, because they are the ones
    that look constant-ish from a distance.
    """
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return False
    return {"static", "final"} <= {c.type for c in modifiers.children}


def _java_declarator_names(node, source_bytes: bytes) -> list[str]:
    """Every name one Java `field_declaration` binds, in source order.

    ⚠⚠ `int a, b, c;` is ONE node and THREE declarations. Returning the first
    name would make the discriminator between "indexed" and "silently dropped"
    the presence of `static final`, because the constant channel has bound every
    declarator since #428 -- the shape of #732's capitalisation incoherence,
    where which declarations became symbols depended on how they were spelled.
    """
    names: list[str] = []
    for declarator in node.children:
        parse_budget.checkpoint()
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        if name_node is None:
            continue
        names.append(
            source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
        )
    return names


def _extract_java_constants(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Java constants are `static final` fields, N declarators per node (#428)."""
    if not java_field_is_constant(node):
        return []
    return _with_java_field_annotations([
        _constant_symbol(name, node, source_bytes, filename, language)
        for name in _java_declarator_names(node, source_bytes)
    ], node, source_bytes)


def _with_java_field_annotations(symbols: list, node, source_bytes: bytes) -> list:
    """Give every name a field declaration binds the declaration's annotations
    (L-448). `@Id @Column(name="x") private long id, other;` annotates both
    names; the field channels build their symbols without the decorator walk
    the symbol channel runs, so without this a Spring `@Autowired` or a JPA
    `@Column` field recorded none."""
    decorators = _extract_decorators(node, LANGUAGE_REGISTRY["java"], source_bytes)
    if decorators:
        for sym in symbols:
            parse_budget.checkpoint()
            sym.decorators = list(decorators)
    return symbols


def _extract_java_fields(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every Java field that is not a constant, N declarators per node (#735).

    ⚠⚠ **A standing omission, not a regression.** `field_declaration` was never
    in `JAVA_SPEC.symbol_node_types`, so every ordinary field in every Java
    class was absent for the whole life of the spec -- the widest of the nine
    gaps #724's grammar inventory found. The gap READS as being about `final`,
    because `static final` fields do extract; they reach the index through
    `constant_patterns`, a different channel matching the same node type, and
    everything that channel declined had nothing to fall to.

    ⚠ **No scope gate, and that is a fact about this grammar rather than an
    omission here.** Java spells a local `local_variable_declaration`, a
    different node type, so the Kotlin problem of #732 -- where one node type
    served both a member and a local -- cannot arise. `test_java_fields.py`
    asserts it anyway rather than leaving the next reader to trust the claim.
    """
    if java_field_is_constant(node):
        return []
    return _with_java_field_annotations([
        _field_symbol(name, node, source_bytes, filename, language)
        for name in _java_declarator_names(node, source_bytes)
    ], node, source_bytes)


#: The `attr_*` family. ⚠ All three, because a guard written against
#: `attr_accessor` alone is fixed for that spelling only and `attr_reader` is
#: the commonest of them in real Ruby.
_RUBY_ATTR_CALLS = frozenset({"attr_accessor", "attr_reader", "attr_writer"})


def _ruby_class_body(node) -> bool:
    """Is this node a direct statement of a `class` or `module` body?

    ⚠⚠ **Ruby spells a member and a local the same way.** `LIMIT = 3` in a
    class body and `total = 1` in a method are both `assignment`, and
    `attr_accessor :view` and `puts x` are both `call`. Node type alone cannot
    separate them, so scope does: a member is a DIRECT child of the
    `body_statement` of a class or module. A method body is its own
    `body_statement` one level down, so nothing inside one reaches here.
    """
    holder = node.parent
    if holder is None or holder.type != "body_statement":
        return False
    owner = holder.parent
    return owner is not None and owner.type in ("class", "module")


def _extract_ruby_members(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """A Ruby class's constants, class variables and `attr_*` properties (#785).

    Three member forms, all of them absent before this: `LIMIT = 3`,
    `@@count = 0` and `attr_accessor :view`. RUBY_SPEC declares only `method`,
    `singleton_method`, `class` and `module`, so a Ruby class reported its
    methods and nothing else.

    ⚠⚠ **`constant` is the LHS NODE TYPE, not a naming convention.** Ruby's
    grammar has a `constant` node and it is what `LIMIT` parses as, so this
    asks the parser rather than testing whether a name is SCREAMING_CASE --
    which would be a rule about style reproducing a rule the grammar already
    states.

    ⚠ `attr_accessor` generates a reader and a writer, so `property` is what it
    is; `attr_reader` and `attr_writer` generate one each and are the same kind
    of thing. One call may name several, and each is a member.
    """
    if not _ruby_class_body(node):
        return []
    source = ByteSlicedSource(source_bytes)

    if node.type == "assignment":
        target = node.child_by_field_name("left")
        if target is None:
            return []
        name = source[target.start_byte:target.end_byte]
        if target.type == "constant":
            return [_field_symbol(
                name, node, source_bytes, filename, language, kind="constant"
            )]
        if target.type == "class_variable":
            return [_field_symbol(name, node, source_bytes, filename, language)]
        # ⚠ An instance variable (`@x = 1`) at class-body scope is state of the
        # CLASS OBJECT, not of an instance, and is rare enough that indexing it
        # would be a guess about intent. Everything else here is a local.
        return []

    # `call`. ⚠⚠ The node type is also how `include Comparable`, `private` and
    # every DSL macro in every Rails model is spelled, so the called NAME is
    # the discriminator: reading the node type alone would index half a class
    # body as members.
    #
    # ⚠⚠ **And the name is not enough on its own.** `foo.attr_accessor
    # :sneaky` in a class body declares nothing about this class, and reading
    # only the `method` field published `Audit.sneaky` as an owned property
    # appearing nowhere in the source. That is fabrication, and this family
    # fails toward ABSENCE. Found in review.
    #
    # ⚠⚠ **The rule is that we CANNOT RESOLVE a receiver, not that there is
    # never one** -- the first draft of this comment claimed the latter and it
    # is false. `self.attr_accessor :x` and `Audit.attr_accessor :x` in a class
    # body are valid Ruby and really do declare accessors. A receiver is an
    # arbitrary expression, this parser does not evaluate expressions, and an
    # unresolved receiver is UNKNOWN -- which this family renders as absence.
    # So those two are false NEGATIVES, deliberately, and are pinned as limits
    # rather than special-cased by spelling. Found in review, twice.
    if node.child_by_field_name("receiver") is not None:
        return []
    method = node.child_by_field_name("method")
    if method is None:
        return []
    if source[method.start_byte:method.end_byte] not in _RUBY_ATTR_CALLS:
        return []
    args = node.child_by_field_name("arguments")
    if args is None:
        return []
    out = []
    for arg in args.children:
        parse_budget.checkpoint()
        if arg.type == "simple_symbol":
            # `:view` -> `view`; the colon is the literal's syntax, not the name.
            name = source[arg.start_byte:arg.end_byte].lstrip(":")
        elif arg.type == "string":
            name = source[arg.start_byte:arg.end_byte].strip("\"'")
        else:
            continue
        if name:
            out.append(_field_symbol(
                name, node, source_bytes, filename, language, kind="property"
            ))
    return out


def _dart_member_kind(node) -> str:
    """`constant` for a Dart `const` member, `field` for everything else.

    ⚠⚠ **`final` is NOT `constant`, and this is the shared rule deciding it
    again** (`_STATE_KIND_REFINERS`): a member is `constant` only where the
    language's own dedicated constant keyword is used. Dart HAS `const`, so
    `final int limit = 3` is a `field` -- the C# `static readonly` ruling. Apex
    and Groovy went the other way on `static final` for the opposite reason:
    neither has a `const` to reserve the word for.
    """
    return (
        "constant"
        if any(c.type == "const_builtin" for c in node.children)
        else "field"
    )


def _extract_dart_members(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Every member a Dart `declaration` binds (#775).

    DART_SPEC declared `function_signature`, `method_signature` and the type
    forms; a data member is a `declaration` and was in no channel, so a Dart
    class reported its methods and its getters and none of its state.

    ⚠⚠ **Two declarator spellings, and reading one indexes half the class.**
    An ordinary member is `initialized_identifier_list > initialized_identifier
    > identifier`; a `static const` / `static final` member is
    `static_final_declaration_list > static_final_declaration > identifier`.
    They are different node types for the same job, so both are read.

    ⚠ `int a = 1, b = 2;` is two members. One list holds N declarators.

    ⚠ Scoped by `_dart_member_has_an_owner`, which the `_extract_fields`
    dispatcher asks before calling this: a member must sit in a body whose
    OWNER is one of DART_SPEC's containers, so a `declaration` in an
    `extension type` body has nothing to belong to and is not adopted.
    """
    source = ByteSlicedSource(source_bytes)
    kind = _dart_member_kind(node)
    names = []
    for child in node.children:
        parse_budget.checkpoint()
        if child.type not in (
            "initialized_identifier_list", "static_final_declaration_list"
        ):
            continue
        for declarator in child.children:
            parse_budget.checkpoint()
            if declarator.type not in (
                "initialized_identifier", "static_final_declaration"
            ):
                continue
            name_node = next(
                (c for c in declarator.children if c.type == "identifier"), None
            )
            if name_node is not None:
                names.append(source[name_node.start_byte:name_node.end_byte])
    return [
        _field_symbol(name, node, source_bytes, filename, language, kind=kind)
        for name in names
    ]


def _extract_bash_constants(
    node, source_bytes: bytes, filename: str, language: str
) -> list[Symbol]:
    """Bash `readonly X=1` / `declare -r X=1`, which may bind several names at once.

    Only the read-only forms count. `local` and a bare `declare` declare a
    variable, not a constant, so the declaration itself is the evidence and no
    naming heuristic is needed (#428).
    """
    children = list(node.children)
    if not children:
        return []

    keyword = children[0].type
    if keyword not in ("readonly", "declare", "typeset"):
        return []
    if keyword != "readonly":
        # `declare`/`typeset` are only read-only with the -r flag.
        flags = [
            source_bytes[c.start_byte:c.end_byte].decode("utf-8", "replace")
            for c in children
            if c.type == "word"
        ]
        if not any(f.startswith("-") and "r" in f for f in flags):
            return []

    found: list[Symbol] = []
    for child in children:
        parse_budget.checkpoint()
        if child.type != "variable_assignment":
            continue
        name_node = child.child_by_field_name("name")
        if not name_node:
            continue
        name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
        sig = source_bytes[child.start_byte:child.end_byte].decode("utf-8").strip()
        const_bytes = source_bytes[child.start_byte:child.end_byte]
        found.append(
            Symbol(
                id=make_symbol_id(filename, name, "constant"),
                file=filename,
                name=name,
                qualified_name=name,
                kind="constant",
                language=language,
                signature=sig[:100],
                line=child.start_point[0] + 1,
                end_line=child.end_point[0] + 1,
                byte_offset=child.start_byte,
                byte_length=child.end_byte - child.start_byte,
                content_hash=compute_content_hash(const_bytes),
            )
        )
    return found


def _extract_constant(
    node, spec: LanguageSpec, source_bytes: bytes, filename: str, language: str
) -> Optional[Symbol]:
    """Extract a constant (UPPER_CASE top-level assignment)."""
    # Only extract constants at module level for Python
    if node.type == "assignment":
        left = node.child_by_field_name("left")
        if left and left.type == "identifier":
            name = source_bytes[left.start_byte:left.end_byte].decode("utf-8")
            # Check if UPPER_CASE (constant convention)
            if _python_name_is_constant(name):
                # Get the full assignment text as signature
                sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
                const_bytes = source_bytes[node.start_byte:node.end_byte]
                c_hash = compute_content_hash(const_bytes)

                return Symbol(
                    id=make_symbol_id(filename, name, "constant"),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind="constant",
                    language=language,
                    signature=sig[:100],  # Truncate long assignments
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=c_hash,
                )

    # C preprocessor #define macros
    if node.type == "preproc_def":
        name_node = node.child_by_field_name("name")
        if name_node:
            name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
            if name.isupper() or (len(name) > 1 and name[0].isupper() and "_" in name):
                sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
                const_bytes = source_bytes[node.start_byte:node.end_byte]
                c_hash = compute_content_hash(const_bytes)

                return Symbol(
                    id=make_symbol_id(filename, name, "constant"),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind="constant",
                    language=language,
                    signature=sig[:100],
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=c_hash,
                )

    # GDScript: const MAX_SPEED: float = 100.0  (all const declarations are constants)
    if node.type == "const_statement":
        name_node = node.child_by_field_name("name")
        if name_node:
            name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
            sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
            const_bytes = source_bytes[node.start_byte:node.end_byte]
            c_hash = compute_content_hash(const_bytes)
            return Symbol(
                id=make_symbol_id(filename, name, "constant"),
                file=filename,
                name=name,
                qualified_name=name,
                kind="constant",
                language=language,
                signature=sig[:100],
                line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                byte_offset=node.start_byte,
                byte_length=node.end_byte - node.start_byte,
                content_hash=c_hash,
            )

    # Perl: use constant NAME => value
    if node.type == "use_statement":
        children = list(node.children)
        if len(children) >= 3 and children[1].type == "package":
            pkg_name = source_bytes[children[1].start_byte:children[1].end_byte].decode("utf-8")
            if pkg_name == "constant":
                for child in children:
                    parse_budget.checkpoint()
                    if child.type == "list_expression" and child.child_count >= 1:
                        name_node = child.children[0]
                        if name_node.type == "autoquoted_bareword":
                            name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
                            if name.isupper() or (len(name) > 1 and name[0].isupper()):
                                sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
                                const_bytes = source_bytes[node.start_byte:node.end_byte]
                                c_hash = compute_content_hash(const_bytes)
                                return Symbol(
                                    id=make_symbol_id(filename, name, "constant"),
                                    file=filename,
                                    name=name,
                                    qualified_name=name,
                                    kind="constant",
                                    language=language,
                                    signature=sig[:100],
                                    line=node.start_point[0] + 1,
                                    end_line=node.end_point[0] + 1,
                                    byte_offset=node.start_byte,
                                    byte_length=node.end_byte - node.start_byte,
                                    content_hash=c_hash,
                                )

    # Kotlin: `const val NAME = ...`, and `val NAME = ...` when the name reads as
    # a constant.  KOTLIN_SPEC is the ONLY spec that routes property_declaration
    # here -- SWIFT_SPEC sets constant_patterns=[] and reaches its own
    # property_declaration through symbol_node_types instead.  The Swift-shaped
    # branch below therefore never fired for Kotlin: it requires a
    # `value_binding_pattern` child with a `mutability` field, and Kotlin's
    # grammar spells the same thing `binding_pattern_kind > val` with the name
    # under `variable_declaration > simple_identifier` (#428).  It is guarded by
    # language rather than deleted, because a branch keyed only on node type is
    # exactly how this went unreachable in the first place.
    if node.type == "property_declaration" and language == "kotlin":
        name = kotlin_property_name(node, source_bytes)
        if name is None or not kotlin_property_is_constant(node, source_bytes):
            return None

        sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
        const_bytes = source_bytes[node.start_byte:node.end_byte]
        return Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="constant",
            language=language,
            signature=sig[:100],
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(const_bytes),
        )

    # Swift: let MAX_SPEED = 100  (property_declaration with let binding)
    if node.type == "property_declaration":
        # Only extract immutable `let` bindings (not `var`)
        binding = None
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "value_binding_pattern":
                binding = child
                break
        if not binding:
            return None
        mutability = binding.child_by_field_name("mutability")
        if not mutability or mutability.text != b"let":
            return None
        pattern = node.child_by_field_name("name")
        if not pattern:
            return None
        name_node = pattern.child_by_field_name("bound_identifier")
        if not name_node:
            # fallback: first simple_identifier in pattern
            for child in pattern.children:
                parse_budget.checkpoint()
                if child.type == "simple_identifier":
                    name_node = child
                    break
        if not name_node:
            return None
        name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8")
        if not (name.isupper() or (len(name) > 1 and name[0].isupper() and "_" in name)):
            return None
        sig = source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()
        const_bytes = source_bytes[node.start_byte:node.end_byte]
        c_hash = compute_content_hash(const_bytes)
        return Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="constant",
            language=language,
            signature=sig[:100],
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=c_hash,
        )

    # Rust `const NAME: T = ...;` and `static NAME: T = ...;` (#428).
    #
    # ⚠ **`static mut` is excluded, and the exclusion is the declaration's own
    # word.** A `mutable_specifier` child says the binding can change, which is
    # the one thing a constant cannot do -- the same evidence-not-heuristic rule
    # Bash uses to accept `readonly` and reject a bare `declare`.
    #
    # ⚠ No UPPER_CASE filter. Rust's convention is SCREAMING_SNAKE, but `const`
    # is a declaration rather than a convention, so a case test could only
    # remove correct results. This was the reporter's file: 935 `pub const`
    # inside nested `pub mod`s, indexed as zero symbols.
    if node.type in ("const_item", "static_item") and language == "rust":
        if any(c.type == "mutable_specifier" for c in node.children):
            return None
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return None
        name = source_bytes[name_node.start_byte:name_node.end_byte].decode("utf-8", "replace")
        return _constant_symbol(name, node, source_bytes, filename, language)

    # ⚠ JS/TS/TSX bindings are NOT here. They reach `_extract_constants`,
    # which routes them to `_extract_js_bindings` -- one declaration binds N
    # names (`const A = 1, B = 2`) and this function returns at most one
    # symbol, which is how `B` was dropped in silence until #741/#742.
    return None


# ===========================================================================
# Elixir custom extractor
# ===========================================================================

def _get_elixir_args(node) -> Optional[object]:
    """Return the `arguments` named child of an Elixir AST node.

    The Elixir tree-sitter grammar does not expose `arguments` as a named
    field (only `target` is a named field on `call` nodes), so we find it by
    scanning named_children.
    """
    for child in node.named_children:
        parse_budget.checkpoint()
        if child.type == "arguments":
            return child
    return None


# --- Elixir keyword sets ---
_ELIXIR_MODULE_KW = frozenset({"defmodule", "defprotocol", "defimpl"})
_ELIXIR_FUNCTION_KW = frozenset({"def", "defp", "defmacro", "defmacrop", "defguard", "defguardp"})
_ELIXIR_TYPE_ATTRS = frozenset({"type", "typep", "opaque"})
_ELIXIR_SKIP_ATTRS = frozenset({"spec", "impl"})


def _node_text(node, source_bytes: bytes) -> str:
    """Return the decoded text of a tree-sitter node."""
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8").strip()


def _first_named_child(node):
    """Return the first named child of a node, or None."""
    return next((c for c in node.children if c.is_named), None)


def _get_elixir_attr_name(node, source_bytes: bytes) -> Optional[str]:
    """Extract the attribute name from a unary_operator `@attr` node, or None."""
    inner = _first_named_child(node)
    if inner and inner.type == "call":
        target = inner.child_by_field_name("target")
        if target:
            return _node_text(target, source_bytes)
    return None


def _make_elixir_symbol(
    node, source_bytes: bytes, filename: str, name: str, qualified_name: str,
    kind: str, parent_symbol: Optional[Symbol], signature: str, docstring: str = ""
) -> Symbol:
    """Construct a Symbol for an Elixir node."""
    symbol_bytes = source_bytes[node.start_byte:node.end_byte]
    return Symbol(
        id=make_symbol_id(filename, qualified_name, kind),
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        language="elixir",
        signature=signature,
        docstring=docstring,
        parent=parent_symbol.id if parent_symbol else None,
        line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        byte_offset=node.start_byte,
        byte_length=node.end_byte - node.start_byte,
        content_hash=compute_content_hash(symbol_bytes),
    )


def _parse_elixir_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Elixir source and return extracted symbols."""
    spec = LANGUAGE_REGISTRY["elixir"]
    try:
        parser = get_parser(spec.ts_language)
        tree = parser.parse(source_bytes)
    except Exception:
        return []

    symbols: list[Symbol] = []
    _walk_elixir(tree.root_node, source_bytes, filename, symbols, None)
    return symbols


def _walk_elixir(node, source_bytes: bytes, filename: str, symbols: list, parent_symbol: Optional[Symbol]):
    """Recursively walk Elixir AST and extract symbols."""
    parse_budget.checkpoint()
    if node.type == "call":
        target = node.child_by_field_name("target")
        if target is None:
            _walk_elixir_children(node, source_bytes, filename, symbols, parent_symbol)
            return

        keyword = _node_text(target, source_bytes)

        if keyword in _ELIXIR_MODULE_KW:
            sym = _extract_elixir_module(node, keyword, source_bytes, filename, parent_symbol)
            if sym:
                symbols.append(sym)
                # Recurse into do_block with this module as parent
                do_block = _find_elixir_do_block(node)
                if do_block:
                    _walk_elixir_children(do_block, source_bytes, filename, symbols, sym)
                return

        if keyword in _ELIXIR_FUNCTION_KW:
            sym = _extract_elixir_function(node, keyword, source_bytes, filename, parent_symbol)
            if sym:
                symbols.append(sym)
            return

    elif node.type == "unary_operator":
        inner_call = _first_named_child(node)
        if inner_call and inner_call.type == "call":
            inner_target = inner_call.child_by_field_name("target")
            if inner_target:
                attr_name = _node_text(inner_target, source_bytes)
                if attr_name in _ELIXIR_TYPE_ATTRS or attr_name == "callback":
                    sym = _extract_elixir_type_attribute(node, attr_name, inner_call, source_bytes, filename, parent_symbol)
                    if sym:
                        symbols.append(sym)
                    return

    _walk_elixir_children(node, source_bytes, filename, symbols, parent_symbol)


def _walk_elixir_children(node, source_bytes: bytes, filename: str, symbols: list, parent_symbol: Optional[Symbol]):
    for child in node.children:
        parse_budget.checkpoint()
        _walk_elixir(child, source_bytes, filename, symbols, parent_symbol)


def _find_elixir_do_block(call_node) -> Optional[object]:
    """Find the do_block child of a call node."""
    for child in call_node.children:
        parse_budget.checkpoint()
        if child.type == "do_block":
            return child
    return None


def _extract_elixir_module(node, keyword: str, source_bytes: bytes, filename: str, parent_symbol: Optional[Symbol]) -> Optional[Symbol]:
    """Extract a defmodule/defprotocol/defimpl symbol."""
    arguments = _get_elixir_args(node)
    if arguments is None:
        return None

    # For defimpl, find `alias` (implemented module) + `for:` target
    if keyword == "defimpl":
        name = _extract_elixir_defimpl_name(arguments, source_bytes, parent_symbol)
    else:
        name = _extract_elixir_alias_name(arguments, source_bytes)

    if not name:
        return None

    kind = "type" if keyword == "defprotocol" else "class"

    if parent_symbol:
        qualified_name = f"{parent_symbol.qualified_name}.{name}"
    else:
        qualified_name = name

    # Signature: everything up to the do_block
    signature = _build_elixir_signature(node, source_bytes)

    # Moduledoc: look inside do_block
    do_block = _find_elixir_do_block(node)
    docstring = _extract_elixir_moduledoc(do_block, source_bytes) if do_block else ""

    return _make_elixir_symbol(node, source_bytes, filename, name, qualified_name, kind, parent_symbol, signature, docstring)


def _extract_elixir_alias_name(arguments, source_bytes: bytes) -> Optional[str]:
    """Extract module name from an `alias` node in arguments."""
    for child in arguments.children:
        parse_budget.checkpoint()
        if child.type == "alias":
            return source_bytes[child.start_byte:child.end_byte].decode("utf-8").strip()
        # Sometimes the module name is an `atom` (rare) or `identifier`
        if child.type in ("identifier", "atom"):
            return source_bytes[child.start_byte:child.end_byte].decode("utf-8").strip()
    return None


def _extract_elixir_defimpl_name(arguments, source_bytes: bytes, parent_symbol: Optional[Symbol]) -> Optional[str]:
    """Build a name for defimpl: '<Protocol>.<ForModule>' or just the protocol name."""
    # First child is usually the protocol alias
    proto_name = None
    for_name = None

    for child in arguments.children:
        parse_budget.checkpoint()
        if child.type == "alias" and proto_name is None:
            proto_name = source_bytes[child.start_byte:child.end_byte].decode("utf-8").strip()
        # `for:` keyword argument: keywords > pair > (atom "for") + alias
        if child.type == "keywords":
            for pair in child.children:
                parse_budget.checkpoint()
                if pair.type == "pair":
                    key_node = pair.child_by_field_name("key")
                    val_node = pair.child_by_field_name("value")
                    if key_node and val_node:
                        key_text = source_bytes[key_node.start_byte:key_node.end_byte].decode("utf-8").strip()
                        if key_text in ("for", "for:"):
                            for_name = source_bytes[val_node.start_byte:val_node.end_byte].decode("utf-8").strip()

    if proto_name and for_name:
        # e.g. Printable.Integer
        return f"{proto_name}.{for_name}"
    return proto_name


def _extract_elixir_function(node, keyword: str, source_bytes: bytes, filename: str, parent_symbol: Optional[Symbol]) -> Optional[Symbol]:
    """Extract a def/defp/defmacro/defmacrop/defguard/defguardp symbol."""
    arguments = _get_elixir_args(node)
    if arguments is None:
        return None

    # First named child in arguments is a `call` node (the function head)
    func_call = _first_named_child(arguments)
    if func_call is None:
        return None

    # Handle guard: `def foo(x) when is_integer(x)` — binary_operator `when`
    actual_call = func_call
    if func_call.type == "binary_operator":
        left = func_call.child_by_field_name("left")
        if left:
            actual_call = left

    name = _extract_elixir_call_name(actual_call, source_bytes)
    if not name:
        return None

    # Determine kind based on parent context
    if parent_symbol and parent_symbol.kind in ("class", "type"):
        kind = "method"
    else:
        kind = "function"

    if parent_symbol:
        qualified_name = f"{parent_symbol.qualified_name}.{name}"
    else:
        qualified_name = name

    signature = _build_elixir_signature(node, source_bytes)
    docstring = _extract_elixir_doc(node, source_bytes)

    return _make_elixir_symbol(node, source_bytes, filename, name, qualified_name, kind, parent_symbol, signature, docstring)


def _extract_elixir_call_name(call_node, source_bytes: bytes) -> Optional[str]:
    """Extract the function name from a call node's target."""
    if call_node.type == "call":
        target = call_node.child_by_field_name("target")
        if target:
            return source_bytes[target.start_byte:target.end_byte].decode("utf-8").strip()
    if call_node.type == "identifier":
        return source_bytes[call_node.start_byte:call_node.end_byte].decode("utf-8").strip()
    return None


def _build_elixir_signature(node, source_bytes: bytes) -> str:
    """Build function/module signature: text up to the do_block."""
    do_block = _find_elixir_do_block(node)
    if do_block:
        sig_bytes = source_bytes[node.start_byte:do_block.start_byte]
    else:
        sig_bytes = source_bytes[node.start_byte:node.end_byte]
    return sig_bytes.decode("utf-8").strip().rstrip(",").strip()


def _extract_elixir_doc(node, source_bytes: bytes) -> str:
    """Walk backward through prev_named_sibling looking for @doc attribute."""
    prev = node.prev_named_sibling
    while prev is not None:
        parse_budget.checkpoint()
        if prev.type == "unary_operator":
            attr = _get_elixir_attr_name(prev, source_bytes)
            if attr == "doc":
                inner = _first_named_child(prev)
                return _extract_elixir_string_arg(inner, source_bytes)
            if attr in _ELIXIR_SKIP_ATTRS:
                # Skip @spec and @impl, keep walking back
                prev = prev.prev_named_sibling
                continue
            # Some other attribute — stop
            break
        elif prev.type == "comment":
            prev = prev.prev_named_sibling
            continue
        else:
            break
    return ""


def _extract_elixir_moduledoc(do_block, source_bytes: bytes) -> str:
    """Find @moduledoc inside a do_block and extract its string content."""
    if do_block is None:
        return ""
    for child in do_block.children:
        parse_budget.checkpoint()
        if child.type == "unary_operator":
            if _get_elixir_attr_name(child, source_bytes) == "moduledoc":
                inner = _first_named_child(child)
                return _extract_elixir_string_arg(inner, source_bytes)
    return ""


def _extract_elixir_string_arg(call_node, source_bytes: bytes) -> str:
    """Extract string content from @doc/@moduledoc argument (handles both "" and \"\"\"\"\"\")."""
    arguments = _get_elixir_args(call_node)
    if arguments is None:
        return ""

    for child in arguments.children:
        parse_budget.checkpoint()
        if child.type == "string":
            text = source_bytes[child.start_byte:child.end_byte].decode("utf-8")
            return _strip_quotes(text)
        # @doc false → boolean node, not a string
    return ""


def _extract_elixir_type_attribute(node, attr_name: str, inner_call, source_bytes: bytes, filename: str, parent_symbol: Optional[Symbol]) -> Optional[Symbol]:
    """Extract @type/@typep/@opaque as type symbols."""
    # inner_call is the `call` inside `@type name :: expr`
    arguments = _get_elixir_args(inner_call)
    if arguments is None:
        return None

    # The first named child is a `binary_operator` with `::` operator
    # whose left side is the type name (possibly a call for parameterized types)
    for child in arguments.children:
        parse_budget.checkpoint()
        if child.is_named:
            name = _extract_elixir_type_name(child, source_bytes)
            if not name:
                return None

            kind = "type"
            if parent_symbol:
                qualified_name = f"{parent_symbol.qualified_name}.{name}"
            else:
                qualified_name = name

            sig = _node_text(node, source_bytes)
            return _make_elixir_symbol(node, source_bytes, filename, name, qualified_name, kind, parent_symbol, sig)
    return None


def _extract_elixir_type_name(type_expr_node, source_bytes: bytes) -> Optional[str]:
    """Extract just the name from a type expression like `name :: type` or `name(params) :: type`."""
    # `binary_operator` with `::` — left side is the name
    parse_budget.checkpoint()
    if type_expr_node.type == "binary_operator":
        left = type_expr_node.child_by_field_name("left")
        if left:
            return _extract_elixir_type_name(left, source_bytes)
    # Plain `call` like `name(params)` — name is the target
    if type_expr_node.type == "call":
        target = type_expr_node.child_by_field_name("target")
        if target:
            return source_bytes[target.start_byte:target.end_byte].decode("utf-8").strip()
    # Plain identifier
    if type_expr_node.type in ("identifier", "atom"):
        return source_bytes[type_expr_node.start_byte:type_expr_node.end_byte].decode("utf-8").strip()
    return None


# ⚠⚠ `_disambiguate_overloads` was deleted here in #821. It was the pre-merge
# copy of the renumbering -- superseded by `_disambiguate_and_compute_complexity`
# below, called by nothing in the tree, and carrying this issue's defect
# UNFIXED. A second generator of one rule is the 08-19 standing lesson, and the
# next reader reaching for it by name would have reintroduced the dangling
# parent with the fix sitting one function away. The ordinal rule has one
# implementation.


_CALLABLE_KINDS = frozenset({"function", "method"})


def _disambiguate_and_compute_complexity(
    symbols: list[Symbol], source_bytes: bytes,
    python_parameter_counts: Optional[dict[int, int]] = None,
) -> list[Symbol]:
    """Disambiguate overloads + compute complexity in a single pass.

    Merges two formerly separate O(N) passes into one to reduce overhead.
    """
    # Quick check for duplicates using a set (faster than Counter for common case)
    seen_ids: set[str] = set()
    has_duplicates = False
    for sym in symbols:
        parse_budget.checkpoint()
        if sym.id in seen_ids:
            has_duplicates = True
            break
        seen_ids.add(sym.id)

    # Single pass: disambiguate (if needed) + compute complexity
    ordinals: dict[str, int] = {}
    if has_duplicates:
        from collections import Counter
        id_counts = Counter(s.id for s in symbols)
        duplicated = {sid for sid, count in id_counts.items() if count > 1}

    result = []
    # old id -> the symbols that carried it, in document order (#821).
    renumbered: dict[str, list[Symbol]] = {}
    for sym in symbols:
        parse_budget.checkpoint()
        if has_duplicates and sym.id in duplicated:
            old_id = sym.id
            ordinals[old_id] = ordinals.get(old_id, 0) + 1
            sym.id = f"{old_id}~{ordinals[old_id]}"
            renumbered.setdefault(old_id, []).append(sym)
        if sym.kind in _CALLABLE_KINDS and sym.byte_length > 0:
            body = source_bytes[sym.byte_offset:sym.byte_offset + sym.byte_length].decode("utf-8", errors="replace")
            sym.cyclomatic, sym.max_nesting, sym.param_count = compute_complexity(body, sym.signature)
            parameter_count = (
                python_parameter_counts.get(id(sym))
                if python_parameter_counts is not None else None
            )
            if parameter_count is not None:
                sym.param_count = parameter_count
        result.append(sym)

    if renumbered:
        _repoint_members_at_renumbered_owners(result, renumbered)

    return result if has_duplicates else symbols


def _repoint_members_at_renumbered_owners(
    symbols: list[Symbol], renumbered: dict[str, list[Symbol]]
) -> None:
    """Follow a member whose owner's id just moved out from under it (#821).

    Every member channel stamps `parent` with the owner's id DURING the walk,
    and the ordinal is appended here, afterwards. Both twins were stamped with
    the same string, so after renumbering that string belongs to neither.

    ⚠⚠ **The symptom is a member PROMOTED TO TOP LEVEL, not a member lost.**
    `build_symbol_tree` (`parser/hierarchy.py`) appends a child whose `parent`
    does not resolve to `roots`, so `get_file_outline` rendered a field or a
    method beside the classes as though it were module scope. ⚠ The consumer
    is `get_file_outline`; `get_class_hierarchy` never reads `parent` at all,
    and an earlier draft of this comment sent a reader to it.

    ⚠⚠ **The twin is chosen by CONTAINMENT, because that is the relationship
    that made the member a member.** The stale string cannot say which twin it
    meant -- both had it -- and neither a name nor a line is an identity. The
    member's bytes sit inside exactly one twin's bytes, and the innermost
    containing twin wins so that nesting cannot pick an outer one.

    ⚠⚠ **A member no twin CONTAINS has an UNKNOWN owner and is given NONE.**
    Rust attaches a method to an `impl` block and Go to a receiver, so neither
    sits inside the type it belongs to, and no syntax in the file says which
    twin is meant: `#[cfg(unix)] impl Conf` and `#[cfg(windows)] impl Conf`
    are distinguished by a predicate this parser does not evaluate. **A first
    or nearest twin would be a guess that reads as a fact** -- the first draft
    of this fix took `twins[0]` and filed `#[cfg(windows)]`'s method under the
    `#[cfg(unix)]` struct, in valid compiling Rust, which is the corpus #821
    was filed from. That is worse than the defect it replaced, because a
    dangling pointer is visibly broken and a wrong owner is not. Absence over
    fabrication, the family rule.

    ⚠ **Only the POINTER says unknown.** `qualified_name` AND the `id` both
    still read `Conf.only_win`, so an id-keyed consumer sees a named owner
    while a parent-keyed one sees none. That is not an oversight: an id is a
    NAME, not a pointer, and `make_symbol_id` is keyed on the qualified name,
    so moving it would re-id the symbol to say something the parser cannot
    establish either. Said here because the next reader will find the id and
    think the pointer was dropped by mistake.

    ⚠ Only ids that were actually renumbered are touched. A file with no
    duplicates never reaches this function, and inside one that does, a member
    whose owner was unique keeps its pointer untouched.
    """
    for symbol in symbols:
        parse_budget.checkpoint()
        twins = renumbered.get(symbol.parent or "")
        if not twins:
            continue
        start, end = symbol.byte_offset, symbol.byte_offset + symbol.byte_length
        containing = [
            twin
            for twin in twins
            # ⚠ `is not symbol` costs one clause and removes a class: a symbol
            # contains itself, so a container that ever shared an id with its
            # own nested namesake would become its own parent, and
            # `flatten_tree` would recurse without bound. No language reaches
            # it today -- every one of them qualifies a nested namesake, so the
            # ids differ -- which is exactly why it would arrive unannounced.
            if twin is not symbol
            and twin.byte_offset <= start
            and end <= twin.byte_offset + twin.byte_length
        ]
        # `max` by start byte is the INNERMOST of several containing twins.
        symbol.parent = (
            max(containing, key=lambda t: t.byte_offset).id if containing else None
        )


# ---------------------------------------------------------------------------
# Blade template parser (regex-based; no tree-sitter grammar available)
# ---------------------------------------------------------------------------

_BLADE_SYMBOL_PATTERNS: list[tuple[str, str, str]] = [
    ("type",     r"@extends\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("method",   r"@section\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("class",    r"@component\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("function", r"@include(?:If|When|Unless|First)?\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("constant", r"@push\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("constant", r"@stack\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("method",   r"@slot\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("method",   r"@yield\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
    ("class",    r"@livewire\s*\(\s*['\"](?P<name>[^'\"]+)['\"]", "name"),
]

# ---------------------------------------------------------------------------
# Verse (UEFN) — regex-based symbol extraction for Epic's Verse language
# ---------------------------------------------------------------------------
#
# No tree-sitter grammar exists for Verse, so this parser uses regex with a
# multi-pass strategy similar to the Blade parser above.
#
# PRIMARY USE CASE: Token-efficient lookup of UEFN API digest files.
#
# Epic ships Fortnite/UEFN API definitions as `.verse` digest files that are
# very large (the three standard digest files total ~800KB / ~200k tokens):
#
#   Fortnite.digest.verse    587KB  12,258 lines  3,608 symbols  ~147k tokens
#   Verse.digest.verse       125KB   2,368 lines    622 symbols   ~31k tokens
#   UnrealEngine.digest.verse 91KB   1,495 lines    326 symbols   ~23k tokens
#
# Loading even one of these into an LLM context window is expensive.
# With jcodemunch indexing, a typical symbol lookup returns ~94 tokens
# instead of ~147,000 — a 99.9% reduction. A search returning 10 signature
# matches costs ~130 tokens vs the full file's ~147k.
#
# ARCHITECTURE:
#
# Verse uses indentation-based scoping with a distinctive declaration syntax:
#
#   name<specifiers> := kind<specifiers>(parents):
#       member<specifiers>(...)<effects>:return_type
#       var Name<specifiers>:type
#
# Extension methods use receiver syntax:
#   (Param:type).MethodName<specifiers>()<effects>:return_type
#
# Digest files use path-prefixed declarations for namespace qualification:
#   (/Fortnite.com:)UI<public> := module:
#
# Decorators use @attribute syntax:
#   @editable
#   @available {MinUploadedAtFNVersion := 3800}
#
# The parser runs in 5 passes to handle declaration priority correctly:
#   Pass 1: Container definitions (module, class, interface, struct, enum, trait)
#   Pass 2: Extension methods — (Receiver:type).Method() syntax
#   Pass 3: Regular methods — indented Name(params) inside containers
#   Pass 4: Variables — var Name:type declarations
#   Pass 5: Constants — Name:type = value assignments
#
# IMPORTANT — Character vs byte offset handling:
#
# Python regex operates on decoded strings where multi-byte UTF-8 characters
# (e.g., smart quotes U+2019 = 3 bytes) count as 1 character. But the
# retrieval path (get_symbol_content) does binary f.seek(byte_offset), so
# stored byte_offset values MUST be real byte positions — not character
# positions. The char_pos_to_byte_pos() helper handles this conversion.
# The Verse digest files contain multi-byte UTF-8 characters in docstrings
# (smart quotes), which affects ~60% of all extracted symbols.

# Shared regex fragment for Verse specifiers like <public>, <native><override>
_VERSE_SPECS = r'(?:<[a-z_]+>)*'

# --- Pass 1 regex: Container definitions ---
# Matches: name<specs> := kind<specs>(parents):
# Also:    (/Fortnite.com:)name<specs> := module:
_VERSE_DEF_RE = re.compile(
    r'^([ \t]*)'                                   # (1) indentation — [ \t] only, NOT \s (which captures \n in MULTILINE)
    r'(?:\([^)]*:\))?'                             # optional path prefix e.g. (/Fortnite.com:)
    r'([\w]+)'                                     # (2) name
    r'(' + _VERSE_SPECS + r')'                     # (3) specifiers e.g. <public><native>
    r'\s*:=\s*'                                    # := assignment operator
    r'(module|class|interface|struct|enum|trait)'   # (4) kind keyword
    r'(' + _VERSE_SPECS + r')'                     # (5) kind specifiers e.g. <concrete>
    r'(?:\(([^)]*)\))?'                            # (6) optional parent types e.g. (base_class)
    r'\s*:',                                       # trailing colon (starts indented block)
    re.MULTILINE,
)

# --- Pass 3 regex: Method/function members ---
# Matches: Name<specs>(params)<effects>:return_type
# Also:    (/Path:)Name<specs>(...)
_VERSE_METHOD_RE = re.compile(
    r'^([ \t]+)'                                   # (1) indentation — must be indented (inside a container)
    r'(?:\([^)]*:\))?'                             # optional path prefix
    r'([\w]+)'                                     # (2) name
    r'(' + _VERSE_SPECS + r')'                     # (3) specifiers
    r'\(([^)]*)\)'                                 # (4) parameters
    r'(' + _VERSE_SPECS + r')'                     # (5) effect specifiers e.g. <decides><transacts>
    r'(?::(\S+))?'                                 # (6) optional return type
    r'.*$',                                        # rest of line (may contain = external {})
    re.MULTILINE,
)

# --- Pass 2 regex: Extension methods ---
# Matches: (Param:type).Name<specs>(params)<effects>:return_type
_VERSE_EXT_METHOD_RE = re.compile(
    r'^([ \t]*)'                                   # (1) indentation
    r'\(([^)]+)\)'                                 # (2) receiver e.g. (InCharacter:fort_character)
    r'\.([\w]+)'                                   # (3) method name after dot
    r'(' + _VERSE_SPECS + r')'                     # (4) specifiers
    r'\(([^)]*)\)'                                 # (5) parameters
    r'(' + _VERSE_SPECS + r')'                     # (6) effect specifiers
    r'(?::(\S+))?'                                 # (7) optional return type
    r'.*$',
    re.MULTILINE,
)

# --- Pass 4 regex: Variable declarations ---
# Matches: var Name<specs>:type  or  var<private> Name:type
_VERSE_VAR_RE = re.compile(
    r'^([ \t]+)'                                   # (1) indentation (must be inside container)
    r'var(?:<[a-z_]+>)?'                           # var keyword with optional specifier
    r'\s+'
    r'([\w]+)'                                     # (2) name
    r'(' + _VERSE_SPECS + r')'                     # (3) specifiers
    r':([^\s=]+)'                                  # (4) type (up to whitespace or =)
    r'.*$',
    re.MULTILINE,
)

# --- Pass 5 regex: Constants/values ---
# Matches: Name<specs>:type = ...
# Also:    (/Path:)Name<specs>:type = external {}
_VERSE_CONST_RE = re.compile(
    r'^([ \t]+)'                                   # (1) indentation (must be inside container)
    r'(?:\([^)]*:\))?'                             # optional path prefix
    r'([\w]+)'                                     # (2) name
    r'(' + _VERSE_SPECS + r')'                     # (3) specifiers
    r':(\S+)'                                      # (4) type
    r'\s*=\s*'                                     # = assignment
    r'.*$',
    re.MULTILINE,
)

# Enum value (simple identifier on its own line — currently unused, reserved for future)
_VERSE_ENUM_VAL_RE = re.compile(
    r'^(\s+)'                                      # (1) indentation
    r'([\w]+)'                                     # (2) name
    r'\s*$',
    re.MULTILINE,
)

# Module import path comment: # Module import path: /Something/Path
_VERSE_MODULE_PATH_RE = re.compile(
    r'#\s*Module import path:\s*(\S+)',
)

# Decorator line: @editable, @available {MinUploadedAtFNVersion := 3800}
_VERSE_DECORATOR_RE = re.compile(
    r'^(\s*)@(\w+)\s*(.*?)$',
    re.MULTILINE,
)


def _parse_verse_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Verse (UEFN) source files using regex.

    Designed for Epic's Verse API digest files (Fortnite.digest.verse,
    Verse.digest.verse, UnrealEngine.digest.verse). These files define the
    entire UEFN API surface — thousands of classes, methods, and constants —
    and are too large to load into an LLM context window directly (~200k
    tokens for all three). Indexing them with jcodemunch reduces a typical
    symbol lookup from ~147,000 tokens to ~94 tokens (99.9% savings).

    The parser runs in 5 ordered passes so earlier passes take priority over
    later ones via seen_ids deduplication:

      Pass 1: Container definitions (module, class, interface, struct, enum)
      Pass 2: Extension methods — (Receiver:type).Method() syntax
      Pass 3: Regular methods — indented Name(params) inside containers
      Pass 4: Variable declarations — var Name:type
      Pass 5: Constants — Name:type = value

    Parent-child relationships are determined by line-range containment: each
    container records its start/end line, and members are assigned to the
    innermost container whose line range encloses them and whose indentation
    is less than the member's.

    Args:
        source_bytes: Raw file content (binary). Used for byte-offset
            calculation and content hashing.
        filename: The file's path/name for symbol IDs.

    Returns:
        List of Symbol objects sorted by line number, with correct
        byte_offset/byte_length for binary file seeking.
    """
    content = source_bytes.decode("utf-8", errors="replace")
    lines = content.splitlines()

    # ── Dual offset tables (char-based and byte-based) ──────────────────
    #
    # Why two tables? Python regex .start() returns CHARACTER positions in
    # the decoded string, but get_symbol_content() does f.seek(byte_offset)
    # in binary mode — it needs BYTE positions.
    #
    # For pure ASCII files these are identical. But the Verse digest files
    # contain multi-byte UTF-8 characters (e.g., smart quotes U+2019 = 3
    # bytes \xe2\x80\x99 in docstrings). In Fortnite.digest.verse, ~60% of
    # symbols appear after such characters, so their char offset diverges
    # from their byte offset. Without this conversion, get_symbol_content()
    # would seek to the wrong file position and return corrupted content.
    char_line_starts: list[int] = []  # cumulative character offset per line
    byte_line_starts: list[int] = []  # cumulative byte offset per line
    char_off = 0
    byte_off = 0
    for line in lines:
        parse_budget.checkpoint()
        char_line_starts.append(char_off)
        byte_line_starts.append(byte_off)
        char_off += len(line) + 1              # +1 for \n (char count)
        byte_off += len(line.encode("utf-8")) + 1  # +1 for \n (byte count)

    def char_to_line(char_pos: int) -> int:
        """Map a character offset (from regex .start()) to a 1-indexed line number.

        Uses binary search over char_line_starts for O(log n) lookup.
        """
        lo, hi = 0, len(char_line_starts) - 1
        while lo < hi:
            parse_budget.checkpoint()
            mid = (lo + hi + 1) // 2
            if char_line_starts[mid] <= char_pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1  # 1-indexed

    def char_pos_to_byte_pos(char_pos: int) -> int:
        """Convert a character offset (from regex .start()) to a real byte offset.

        This is the critical bridge between regex (which operates on decoded
        Python strings) and file I/O (which operates on raw bytes). The
        algorithm:
          1. Binary-search char_line_starts to find which line char_pos is on
          2. Compute how many chars into that line: char_pos - line_char_start
          3. Encode just that line prefix to UTF-8 to get exact byte count
          4. Return: byte_line_start + encoded_prefix_byte_length

        This matches tree-sitter's node.start_byte behavior for languages
        that have tree-sitter grammars.
        """
        # Find the 0-based line index via binary search
        lo, hi = 0, len(char_line_starts) - 1
        while lo < hi:
            parse_budget.checkpoint()
            mid = (lo + hi + 1) // 2
            if char_line_starts[mid] <= char_pos:
                lo = mid
            else:
                hi = mid - 1
        line_idx = lo
        # Encode the chars before char_pos on this line to get byte count
        char_into_line = char_pos - char_line_starts[line_idx]
        line_prefix = lines[line_idx][:char_into_line]
        return byte_line_starts[line_idx] + len(line_prefix.encode("utf-8"))

    # ── Docstring and decorator extraction ──────────────────────────────
    #
    # Verse uses # line comments for documentation and @attribute for
    # decorators. Both appear on lines immediately above a declaration.
    # We walk upward from the declaration line, skipping decorators when
    # gathering comments (and vice versa).

    def _get_preceding_comment(line_idx: int) -> str:
        """Gather # comment lines immediately above line_idx (0-indexed).

        Walks upward, collecting comment text and skipping @decorator lines
        that may be interspersed. Returns joined text with # prefix stripped.
        """
        doc_lines: list[str] = []
        i = line_idx - 1
        while i >= 0:
            parse_budget.checkpoint()
            stripped = lines[i].strip()
            if stripped.startswith("#"):
                doc_lines.append(stripped.lstrip("# ").strip())
                i -= 1
            elif stripped.startswith("@"):
                i -= 1  # decorators can appear between comment and declaration
            else:
                break
        doc_lines.reverse()
        return "\n".join(doc_lines)

    def _get_decorators(line_idx: int) -> list[str]:
        """Gather @decorator lines immediately above line_idx (0-indexed).

        Walks upward, collecting decorator text and skipping # comment lines.
        Returns decorators in source order (top to bottom).
        """
        decs: list[str] = []
        i = line_idx - 1
        while i >= 0:
            parse_budget.checkpoint()
            stripped = lines[i].strip()
            if stripped.startswith("@"):
                decs.append(stripped)
                i -= 1
            elif stripped.startswith("#"):
                i -= 1  # skip comments between decorators
            else:
                break
        decs.reverse()
        return decs

    # ── Indentation-based block detection ───────────────────────────────

    def _find_block_end(start_line_idx: int, base_indent: int) -> int:
        """Find the last line of an indentation block starting at start_line_idx.

        Verse uses indentation for scoping (like Python). A block ends when
        a non-blank, non-comment line appears at the base indentation level
        or less. Blank lines, comments, and decorator lines are skipped
        (they don't terminate a block).

        Returns: 0-indexed line number of the last line in the block.
        """
        last = start_line_idx
        for i in range(start_line_idx + 1, len(lines)):
            parse_budget.checkpoint()
            stripped = lines[i].strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("@"):
                continue  # blank, comment, or decorator lines don't end blocks
            indent = len(lines[i]) - len(lines[i].lstrip())
            if indent <= base_indent:
                break
            last = i
        return last

    # ── Symbol collection state ─────────────────────────────────────────

    symbols: list[Symbol] = []
    seen_ids: set[str] = set()  # prevents duplicates across passes

    # Containers track: (indent, qualified_name, kind_raw, start_line, end_line)
    # Used for parent assignment via line-range containment. This approach
    # correctly handles sibling containers at the same indent level — a
    # pure indent-only strategy would incorrectly assign members of a later
    # container to an earlier sibling.
    containers: list[tuple[int, str, str, int, int]] = []

    def _find_parent(member_line_1idx: int, member_indent: int) -> "Optional[str]":
        """Find the innermost container enclosing this member.

        Uses both indentation (member must be more indented than container)
        and line-range containment (member line must fall within container's
        start..end range). When multiple containers qualify, picks the one
        with the greatest indentation (innermost nesting).

        Args:
            member_line_1idx: 1-indexed line number of the member.
            member_indent: Column indentation of the member.

        Returns:
            Qualified name of the parent container, or None if top-level.
        """
        best = None
        for _indent, cname, _ckind, cstart, cend in containers:
            parse_budget.checkpoint()
            if member_indent > _indent and cstart <= member_line_1idx <= cend:
                if best is None or _indent > best[0]:
                    best = (_indent, cname)
        return best[1] if best else None

    # Optional module path from header comment (e.g., # Module import path: /Verse.org/...)
    module_path = ""
    mp_match = _VERSE_MODULE_PATH_RE.search(content)
    if mp_match:
        module_path = mp_match.group(1)

    # ── Pass 1: Container definitions ───────────────────────────────────
    #
    # Extracts module, class, interface, struct, enum, and trait declarations.
    # These are the "containers" that hold methods, vars, and constants.
    # Must run first so containers[] is populated for parent lookups in
    # later passes.
    #
    # Containers store byte_offset/byte_length spanning their FULL block
    # (declaration line through last indented member), so get_symbol()
    # returns the complete definition including all members.

    for m in _VERSE_DEF_RE.finditer(content):
        parse_budget.checkpoint()
        indent_str = m.group(1)
        indent = len(indent_str)
        name = m.group(2)
        specs = m.group(3)
        kind_raw = m.group(4)
        kind_specs = m.group(5)
        parents = m.group(6) or ""

        # Use group(2) (the name) for line lookup — group(1) is indentation,
        # and m.start(0) could include characters from a prior line due to
        # ^ anchor behavior in MULTILINE mode with [ \t]* matching empty.
        line_idx = char_to_line(m.start(2)) - 1  # 0-indexed
        end_line_idx = _find_block_end(line_idx, indent)

        # Map Verse declaration kinds to jcodemunch symbol kinds.
        # Modules map to "class" because they act as namespaces/containers.
        kind_map = {
            "module": "class",
            "class": "class",
            "interface": "type",
            "struct": "type",
            "enum": "type",
            "trait": "type",
        }
        kind = kind_map.get(kind_raw, "type")

        sig_parts = [f"{name}{specs} := {kind_raw}{kind_specs}"]
        if parents:
            sig_parts.append(f"({parents})")
        signature = "".join(sig_parts)

        docstring = _get_preceding_comment(line_idx)
        decorators = _get_decorators(line_idx)

        parent_name = _find_parent(line_idx + 1, indent)

        qualified = f"{parent_name}.{name}" if parent_name else name
        sym_id = make_symbol_id(filename, qualified, kind)

        if sym_id not in seen_ids:
            seen_ids.add(sym_id)
            match_bytes = m.group(0).encode("utf-8")

            # Compute byte range for the entire container block.
            # block_byte_start = byte position of the declaration line.
            # block_byte_end = end of the last indented member line.
            block_byte_start = char_pos_to_byte_pos(m.start())
            if end_line_idx < len(byte_line_starts):
                block_byte_end = byte_line_starts[end_line_idx] + len(lines[end_line_idx].encode("utf-8"))
            else:
                block_byte_end = block_byte_start + len(match_bytes)

            symbols.append(Symbol(
                id=sym_id,
                file=filename,
                name=name,
                qualified_name=qualified,
                kind=kind,
                language="verse",
                signature=signature,
                docstring=docstring,
                decorators=decorators,
                parent=make_symbol_id(filename, parent_name, "class") if parent_name else None,
                line=line_idx + 1,
                end_line=end_line_idx + 1,
                byte_offset=block_byte_start,
                byte_length=block_byte_end - block_byte_start,
                content_hash=compute_content_hash(source_bytes[block_byte_start:block_byte_end]),
            ))

        # Register container for parent lookups in passes 2-5
        containers.append((indent, qualified, kind_raw, line_idx + 1, end_line_idx + 1))

    # ── Pass 2: Extension methods ───────────────────────────────────────
    #
    # Verse extension methods use receiver syntax:
    #   (InPlayer:player).GetScore<public>()<transacts>:int
    #
    # These are matched separately because they have a distinctive
    # (Receiver:type).Name pattern that doesn't overlap with regular methods.

    for m in _VERSE_EXT_METHOD_RE.finditer(content):
        parse_budget.checkpoint()
        indent_str = m.group(1)
        indent = len(indent_str)
        receiver = m.group(2)
        name = m.group(3)
        specs = m.group(4)
        params = m.group(5)
        effects = m.group(6)
        ret_type = m.group(7) or ""

        line_idx = char_to_line(m.start(2)) - 1
        sig = f"({receiver}).{name}{specs}({params}){effects}"
        if ret_type:
            sig += f":{ret_type}"

        # Qualified name uses the receiver type (e.g., player.GetScore)
        recv_type = receiver.split(":")[-1].strip() if ":" in receiver else receiver
        qualified = f"{recv_type}.{name}"

        # Extension methods can appear inside module blocks
        parent_name = _find_parent(line_idx + 1, indent)
        if parent_name:
            qualified = f"{parent_name}.{name}"

        sym_id = make_symbol_id(filename, qualified, "method")

        if sym_id not in seen_ids:
            seen_ids.add(sym_id)
            docstring = _get_preceding_comment(line_idx)
            decorators = _get_decorators(line_idx)
            match_bytes = m.group(0).encode("utf-8")

            symbols.append(Symbol(
                id=sym_id,
                file=filename,
                name=name,
                qualified_name=qualified,
                kind="method",
                language="verse",
                signature=sig,
                docstring=docstring,
                decorators=decorators,
                parent=make_symbol_id(filename, parent_name, "class") if parent_name else None,
                line=line_idx + 1,
                end_line=line_idx + 1,
                byte_offset=char_pos_to_byte_pos(m.start()),
                byte_length=len(match_bytes),
                content_hash=compute_content_hash(match_bytes),
            ))

    # ── Pass 3: Regular methods inside containers ───────────────────────
    #
    # Matches indented Name(params) declarations that weren't already
    # captured as container definitions (Pass 1) or extension methods
    # (Pass 2). Requires a parent container — top-level functions with
    # params would be unusual in digest files and are skipped.

    for m in _VERSE_METHOD_RE.finditer(content):
        parse_budget.checkpoint()
        indent_str = m.group(1)
        indent = len(indent_str)
        name = m.group(2)
        specs = m.group(3)
        params = m.group(4)
        effects = m.group(5)
        ret_type = m.group(6) or ""

        line_idx = char_to_line(m.start(2)) - 1

        # Guard: skip lines already handled by other passes
        full_line = lines[line_idx].strip() if line_idx < len(lines) else ""
        if ":=" in full_line:
            continue  # definition line (Pass 1)
        if full_line.startswith("var"):
            continue  # variable declaration (Pass 4)

        parent_name = _find_parent(line_idx + 1, indent)

        if not parent_name:
            continue  # methods must be inside a container

        qualified = f"{parent_name}.{name}"
        kind = "method"
        sym_id = make_symbol_id(filename, qualified, kind)

        if sym_id not in seen_ids:
            seen_ids.add(sym_id)
            sig = f"{name}{specs}({params}){effects}"
            if ret_type:
                sig += f":{ret_type}"

            docstring = _get_preceding_comment(line_idx)
            decorators = _get_decorators(line_idx)
            match_bytes = m.group(0).encode("utf-8")

            symbols.append(Symbol(
                id=sym_id,
                file=filename,
                name=name,
                qualified_name=qualified,
                kind=kind,
                language="verse",
                signature=sig,
                docstring=docstring,
                decorators=decorators,
                parent=make_symbol_id(filename, parent_name, "class") if parent_name else None,
                line=line_idx + 1,
                end_line=line_idx + 1,
                byte_offset=char_pos_to_byte_pos(m.start()),
                byte_length=len(match_bytes),
                content_hash=compute_content_hash(match_bytes),
            ))

    # ── Pass 4: Variable declarations ───────────────────────────────────
    #
    # Matches: var Name<specs>:type
    # Stored as "constant" kind (jcodemunch doesn't distinguish var/const).

    for m in _VERSE_VAR_RE.finditer(content):
        parse_budget.checkpoint()
        indent_str = m.group(1)
        indent = len(indent_str)
        name = m.group(2)
        specs = m.group(3)
        var_type = m.group(4)

        line_idx = char_to_line(m.start(2)) - 1

        parent_name = _find_parent(line_idx + 1, indent)

        qualified = f"{parent_name}.{name}" if parent_name else name
        sym_id = make_symbol_id(filename, qualified, "constant")

        if sym_id not in seen_ids:
            seen_ids.add(sym_id)
            sig = f"var {name}{specs}:{var_type}"
            docstring = _get_preceding_comment(line_idx)
            match_bytes = m.group(0).encode("utf-8")

            symbols.append(Symbol(
                id=sym_id,
                file=filename,
                name=name,
                qualified_name=qualified,
                kind="constant",
                language="verse",
                signature=sig,
                docstring=docstring,
                parent=make_symbol_id(filename, parent_name, "class") if parent_name else None,
                line=line_idx + 1,
                end_line=line_idx + 1,
                byte_offset=char_pos_to_byte_pos(m.start()),
                byte_length=len(match_bytes),
                content_hash=compute_content_hash(match_bytes),
            ))

    # ── Pass 5: Constants and value declarations ────────────────────────
    #
    # Matches: Name<specs>:type = external {}
    # This is the most common pattern in digest files for API surface
    # declarations. Runs last so vars (Pass 4) and definitions (Pass 1)
    # take priority via seen_ids.

    for m in _VERSE_CONST_RE.finditer(content):
        parse_budget.checkpoint()
        indent_str = m.group(1)
        indent = len(indent_str)
        name = m.group(2)
        specs = m.group(3)
        const_type = m.group(4)

        line_idx = char_to_line(m.start(2)) - 1

        # Guard: skip lines handled by earlier passes
        full_line = lines[line_idx].strip() if line_idx < len(lines) else ""
        if full_line.startswith("var"):
            continue  # var declaration (Pass 4)
        if ":=" in full_line:
            continue  # definition line (Pass 1)

        parent_name = _find_parent(line_idx + 1, indent)

        qualified = f"{parent_name}.{name}" if parent_name else name
        sym_id = make_symbol_id(filename, qualified, "constant")

        if sym_id not in seen_ids:
            seen_ids.add(sym_id)
            sig = f"{name}{specs}:{const_type}"
            docstring = _get_preceding_comment(line_idx)
            match_bytes = m.group(0).encode("utf-8")

            symbols.append(Symbol(
                id=sym_id,
                file=filename,
                name=name,
                qualified_name=qualified,
                kind="constant",
                language="verse",
                signature=sig,
                docstring=docstring,
                parent=make_symbol_id(filename, parent_name, "class") if parent_name else None,
                line=line_idx + 1,
                end_line=line_idx + 1,
                byte_offset=char_pos_to_byte_pos(m.start()),
                byte_length=len(match_bytes),
                content_hash=compute_content_hash(match_bytes),
            ))

    symbols.sort(key=lambda s: s.line)
    return symbols


_BLADE_COMPILED: list[tuple[str, re.Pattern, str]] = [
    (kind, re.compile(pattern, re.IGNORECASE), group)
    for kind, pattern, group in _BLADE_SYMBOL_PATTERNS
]


def _parse_blade_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract Blade template symbols using regex.

    Scans for directives that define meaningful structural elements:
    @extends, @section, @component, @include*, @push, @stack, @slot,
    @yield, @livewire. No tree-sitter grammar exists for Blade.
    """
    content = source_bytes.decode("utf-8", errors="replace")
    lines = content.splitlines()

    line_start_offsets: list[int] = []
    offset = 0
    for line in lines:
        parse_budget.checkpoint()
        line_start_offsets.append(offset)
        offset += len(line.encode("utf-8")) + 1

    def byte_to_line(byte_pos: int) -> int:
        lo, hi = 0, len(line_start_offsets) - 1
        while lo < hi:
            parse_budget.checkpoint()
            mid = (lo + hi + 1) // 2
            if line_start_offsets[mid] <= byte_pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    symbols: list[Symbol] = []
    seen: set[tuple[str, str]] = set()

    for kind, pattern, group in _BLADE_COMPILED:
        parse_budget.checkpoint()
        for m in pattern.finditer(content):
            parse_budget.checkpoint()
            name = m.group(group)
            key = (kind, name)
            if key in seen:
                continue
            seen.add(key)

            line_no = byte_to_line(m.start())
            directive_text = m.group(0)
            sym_bytes = directive_text.encode("utf-8")
            symbols.append(Symbol(
                id=make_symbol_id(filename, name, kind),
                file=filename,
                name=name,
                qualified_name=name,
                kind=kind,
                language="blade",
                signature=directive_text,
                docstring="",
                parent=None,
                line=line_no,
                end_line=line_no,
                byte_offset=m.start(),
                byte_length=len(sym_bytes),
                content_hash=compute_content_hash(sym_bytes),
            ))

    symbols.sort(key=lambda s: s.line)
    return symbols


# ---------------------------------------------------------------------------
# AL (Business Central) parser (regex-based; no tree-sitter grammar available)
# ---------------------------------------------------------------------------

_AL_OBJECT_TYPES_TYPE = frozenset({"enum", "interface"})

# Parent-type filter sets for child-symbol passes
_AL_ENUM_PARENTS = frozenset({"enum", "enumextension"})
_AL_PAGE_ACTION_PARENTS = frozenset({"page", "pageextension"})
_AL_KEY_PARENTS = frozenset({"table", "tableextension"})
_AL_COLUMN_PARENTS = frozenset({"report", "query", "reportextension"})
_AL_FIELDGROUP_PARENTS = frozenset({"table", "tableextension"})
_AL_DATAITEM_PARENTS = frozenset({"report", "query", "reportextension"})
_AL_XMLPORT_PARENTS = frozenset({"xmlport"})
_AL_EVENT_PARENTS = frozenset({"controladdin"})
_AL_PAGE_FIELD_PARENTS = frozenset({"page", "pageextension"})

_AL_OBJECT_RE = re.compile(
    r"^(?P<objtype>table|page|codeunit|report|xmlport|query|enum|interface|"
    r"controladdin|profile|pagecustomization|entitlement|permissionset|"
    r"permissionsetextension|tableextension|pageextension|enumextension|reportextension)"
    r"\s+(?:(?P<objid>\d+)\s+)?(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))"
    r"(?:\s+extends\s+(?:\"[^\"]+\"|[A-Za-z_]\w*))?",
    re.MULTILINE | re.IGNORECASE,
)

_AL_PROCEDURE_RE = re.compile(
    r"(?P<access>local|internal|protected)\s+procedure\s+(?P<name>[A-Za-z_]\w*)\s*\((?P<params>[^)]*)\)(?:\s*:\s*(?P<return>[^;\n{]+))?"
    r"|procedure\s+(?P<name2>[A-Za-z_]\w*)\s*\((?P<params2>[^)]*)\)(?:\s*:\s*(?P<return2>[^;\n{]+))?",
    re.MULTILINE | re.IGNORECASE,
)

_AL_TRIGGER_RE = re.compile(
    r"trigger\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE | re.IGNORECASE,
)

_AL_FIELD_RE = re.compile(
    r"field\s*\(\s*(?P<id>\d+)\s*;\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<type>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_ENUM_VALUE_RE = re.compile(
    r"value\s*\(\s*(?P<id>\d+)\s*;\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_ACTION_RE = re.compile(
    r"action\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_KEY_RE = re.compile(
    r"key\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<columns>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_COLUMN_RE = re.compile(
    r"column\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<source>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_FIELDGROUP_RE = re.compile(
    r"fieldgroup\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<fields>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_DATAITEM_RE = re.compile(
    r"dataitem\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<source>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_XMLPORT_ELEMENT_RE = re.compile(
    r"(?P<elemtype>tableelement|textelement|fieldelement|fieldattribute)\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*(?:;\s*(?P<source>[^)]+))?\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_EVENT_RE = re.compile(
    r"event\s+(?P<name>[A-Za-z_]\w*)\s*\((?P<params>[^)]*)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_PAGE_FIELD_RE = re.compile(
    r"field\s*\(\s*(?:\"(?P<qname>[^\"]+)\"|(?P<iname>[A-Za-z_]\w*))\s*;\s*(?P<source>[^)]+)\)",
    re.MULTILINE | re.IGNORECASE,
)

_AL_VAR_RE = re.compile(
    r"^\s+(?P<name>[A-Za-z_]\w*)\s*:\s*(?P<type>Record\s+\"[^\"]+\"|[A-Za-z_][\w\[\]\s]*?)(?:\s+temporary)?\s*;",
    re.MULTILINE,
)

_AL_ATTR_RE = re.compile(
    r"\[(?P<attr>[A-Za-z_]\w*)\s*(?:\([^]]*\))?\]",
)

_AL_SUMMARY_TAG_RE = re.compile(r"</?summary\b[^>]*>", re.IGNORECASE)


def _parse_al_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract AL (Business Central) symbols using regex.

    Scans for object declarations (table, page, codeunit, etc.),
    procedures, triggers, table fields, enum values, page actions,
    keys, columns, fieldgroups, dataitems, xmlport elements,
    controladdin events, page layout fields, and variable declarations.
    """
    content = source_bytes.decode("utf-8", errors="replace")
    lines = content.splitlines()

    # Build line offset table
    line_start_offsets: list[int] = []
    offset = 0
    for line in lines:
        parse_budget.checkpoint()
        line_start_offsets.append(offset)
        offset += len(line.encode("utf-8")) + 1

    def byte_to_line(byte_pos: int) -> int:
        lo, hi = 0, len(line_start_offsets) - 1
        while lo < hi:
            parse_budget.checkpoint()
            mid = (lo + hi + 1) // 2
            if line_start_offsets[mid] <= byte_pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    # Pass 1: find top-level objects and their byte ranges
    objects: list[tuple[str, str, int, int, str]] = []  # (name, kind, start, end, objtype)
    obj_matches = list(_AL_OBJECT_RE.finditer(content))
    for i, m in enumerate(obj_matches):
        parse_budget.checkpoint()
        objtype = m.group("objtype").lower()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        kind = "type" if objtype in _AL_OBJECT_TYPES_TYPE else "class"
        start = m.start()
        end = obj_matches[i + 1].start() if i + 1 < len(obj_matches) else len(content)
        objects.append((name, kind, start, end, objtype))

    symbols: list[Symbol] = []

    # Emit object symbols
    for name, kind, start, end, _objtype in objects:
        parse_budget.checkpoint()
        line_no = byte_to_line(start)
        sig_end = content.find("\n", start)
        if sig_end == -1:
            sig_end = len(content)
        signature = content[start:sig_end].strip()
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, kind),
            file=filename,
            name=name,
            qualified_name=name,
            kind=kind,
            language="al",
            signature=signature,
            docstring="",
            parent=None,
            line=line_no,
            end_line=line_no,
            byte_offset=start,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _find_parent(pos: int) -> Optional[tuple[str, str, str]]:
        """Find the parent object for a given byte position.

        Returns (name, symbol_id, objtype) or None.
        """
        for name, kind, start, end, objtype in objects:
            parse_budget.checkpoint()
            if start <= pos < end:
                return (name, make_symbol_id(filename, name, kind), objtype)
        return None

    def _extract_al_docstring(pos: int) -> str:
        """Extract doc comment preceding a byte position.

        Checks for /// XML doc comments first, then falls back to // inline comments.
        """
        line_idx = byte_to_line(pos) - 1  # 0-indexed
        # First pass: look for /// XML doc comments
        doc_lines: list[str] = []
        idx = line_idx - 1
        while idx >= 0:
            parse_budget.checkpoint()
            stripped = lines[idx].strip()
            if stripped.startswith("///"):
                doc_lines.insert(0, stripped[3:].strip())
                idx -= 1
            elif _AL_ATTR_RE.match(stripped):
                # Skip past attribute lines to find doc comments above them
                idx -= 1
            else:
                break
        if doc_lines:
            # The XML stays, as it does for C#: `summarizer/xml_doc.py` reads the
            # summary out of it. A local `.replace("<summary>", "")` here was a
            # second copy of that rule, blind to `<Summary>`, to attributes and
            # to `<see cref=.../>`, and a sentence with no period carried the
            # `<param>` markup that followed it into the summary.
            text = " ".join(doc_lines).strip()
            # ⚠ An empty stub (`/// <summary>` + `/// </summary>`) is NO
            # docstring, as it was under the old strip: a non-empty docstring
            # takes the symbol away from the AI summarizer for good.
            if not _AL_SUMMARY_TAG_RE.sub("", text).strip():
                return ""
            return text
        # Fallback: look for // inline comments
        idx = line_idx - 1
        while idx >= 0:
            parse_budget.checkpoint()
            stripped = lines[idx].strip()
            if stripped.startswith("//") and not stripped.startswith("///"):
                doc_lines.insert(0, stripped[2:].strip())
                idx -= 1
            elif _AL_ATTR_RE.match(stripped):
                idx -= 1
            else:
                break
        if doc_lines:
            return " ".join(doc_lines)
        return ""

    def _extract_al_decorators(pos: int) -> list[str]:
        """Extract [Attribute(...)] lines preceding a byte position."""
        line_idx = byte_to_line(pos) - 1  # 0-indexed
        attrs: list[str] = []
        idx = line_idx - 1
        while idx >= 0:
            parse_budget.checkpoint()
            stripped = lines[idx].strip()
            if _AL_ATTR_RE.match(stripped):
                attrs.insert(0, stripped)
                idx -= 1
            elif stripped.startswith("///") or stripped.startswith("//"):
                # Skip past doc comment lines
                idx -= 1
            else:
                break
        return attrs

    # Pass 2: find procedures
    for m in _AL_PROCEDURE_RE.finditer(content):
        parse_budget.checkpoint()
        access = m.group("access") or ""
        name = m.group("name") or m.group("name2")
        params = m.group("params") or m.group("params2") or ""
        ret = m.group("return") or m.group("return2") or ""
        if not name:
            continue

        parent_info = _find_parent(m.start())
        parent_name = parent_info[0] if parent_info else None
        parent_id = parent_info[1] if parent_info else None
        qualified_name = f"{parent_name}.{name}" if parent_name else name

        sig_parts = []
        if access:
            sig_parts.append(access)
        sig_parts.append(f"procedure {name}({params.strip()})")
        if ret:
            sig_parts.append(f": {ret.strip()}")
        signature = " ".join(sig_parts)

        docstring = _extract_al_docstring(m.start())
        decorators = _extract_al_decorators(m.start())

        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "method"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="method",
            language="al",
            signature=signature,
            docstring=docstring,
            decorators=decorators,
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 3: find triggers
    for m in _AL_TRIGGER_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("name")
        parent_info = _find_parent(m.start())
        parent_name = parent_info[0] if parent_info else None
        parent_id = parent_info[1] if parent_info else None
        qualified_name = f"{parent_name}.{name}" if parent_name else name

        signature = f"trigger {name}()"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "method"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="method",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 4: find fields (only in table/tableextension objects)
    for m in _AL_FIELD_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        field_type = m.group("type").strip()
        if not name:
            continue

        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_KEY_PARENTS:  # table/tableextension
            continue
        qualified_name = f"{parent_name}.{name}"

        signature = f"field({m.group('id')}; {name}; {field_type})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 5: find enum values (only in enum/enumextension objects)
    for m in _AL_ENUM_VALUE_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_ENUM_PARENTS:
            continue
        qualified_name = f"{parent_name}.{name}"
        signature = f"value({m.group('id')}; {name})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 6: find page actions (only in page/pageextension objects)
    for m in _AL_ACTION_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_PAGE_ACTION_PARENTS:
            continue
        qualified_name = f"{parent_name}.{name}"
        signature = f"action({name})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "function"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="function",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 7: find keys (only in table/tableextension objects)
    for m in _AL_KEY_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_KEY_PARENTS:
            continue
        columns = m.group("columns").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"key({name}; {columns})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 8: find report/query columns (only in report/query/reportextension)
    for m in _AL_COLUMN_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_COLUMN_PARENTS:
            continue
        source = m.group("source").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"column({name}; {source})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 9: find fieldgroups (only in table/tableextension objects)
    for m in _AL_FIELDGROUP_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_FIELDGROUP_PARENTS:
            continue
        fields = m.group("fields").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"fieldgroup({name}; {fields})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 10: find dataitems (only in report/query/reportextension)
    for m in _AL_DATAITEM_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_DATAITEM_PARENTS:
            continue
        source = m.group("source").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"dataitem({name}; {source})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "type"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="type",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 11: find xmlport elements (only in xmlport objects)
    for m in _AL_XMLPORT_ELEMENT_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_XMLPORT_PARENTS:
            continue
        elemtype = m.group("elemtype").lower()
        source = m.group("source")
        qualified_name = f"{parent_name}.{name}"
        if source:
            signature = f"{elemtype}({name}; {source.strip()})"
        else:
            signature = f"{elemtype}({name})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "type"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="type",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 12: find controladdin events (only in controladdin objects)
    for m in _AL_EVENT_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("name")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_EVENT_PARENTS:
            continue
        params = m.group("params").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"event {name}({params})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "method"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="method",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 13: find page layout fields (only in page/pageextension)
    # These use field(Name; Source) without a numeric ID, unlike table fields
    for m in _AL_PAGE_FIELD_RE.finditer(content):
        parse_budget.checkpoint()
        name = m.group("qname") or m.group("iname")
        if not name:
            continue
        parent_info = _find_parent(m.start())
        if parent_info is None:
            continue
        parent_name, parent_id, parent_objtype = parent_info
        if parent_objtype not in _AL_PAGE_FIELD_PARENTS:
            continue
        # Skip if this position was already matched by the table field regex (has numeric ID)
        line_text = lines[byte_to_line(m.start()) - 1] if byte_to_line(m.start()) <= len(lines) else ""
        if _AL_FIELD_RE.search(line_text):
            continue
        source = m.group("source").strip()
        qualified_name = f"{parent_name}.{name}"
        signature = f"field({name}; {source})"
        line_no = byte_to_line(m.start())
        sym_bytes = signature.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, "constant"),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind="constant",
            language="al",
            signature=signature,
            docstring="",
            parent=parent_id,
            line=line_no,
            end_line=line_no,
            byte_offset=m.start(),
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    # Pass 14: find variable declarations (inside var sections)
    _in_var = False
    for i, line in enumerate(lines):
        parse_budget.checkpoint()
        stripped = line.strip()
        if stripped.lower() == "var":
            _in_var = True
            continue
        if _in_var:
            if stripped.lower().startswith(("begin", "procedure ", "trigger ", "local ", "internal ", "protected ")):
                _in_var = False
                continue
            if not stripped or stripped.startswith("//") or stripped.startswith("{"):
                continue
            vm = _AL_VAR_RE.match(line)
            if vm:
                vname = vm.group("name")
                vtype = vm.group("type").strip()
                # Find parent object for this line
                line_byte = line_start_offsets[i] if i < len(line_start_offsets) else 0
                parent_info = _find_parent(line_byte)
                parent_name = parent_info[0] if parent_info else None
                parent_id = parent_info[1] if parent_info else None
                qualified_name = f"{parent_name}.{vname}" if parent_name else vname
                signature = f"{vname}: {vtype}"
                sym_bytes = signature.encode("utf-8")
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified_name, "constant"),
                    file=filename,
                    name=vname,
                    qualified_name=qualified_name,
                    kind="constant",
                    language="al",
                    signature=signature,
                    docstring="",
                    parent=parent_id,
                    line=i + 1,
                    end_line=i + 1,
                    byte_offset=line_byte,
                    byte_length=len(sym_bytes),
                    content_hash=compute_content_hash(sym_bytes),
                ))

    symbols.sort(key=lambda s: s.line)
    return symbols


# Nix custom symbol extractor
# ---------------------------------------------------------------------------

def _parse_nix_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Nix expression files.

    Nix is a pure expression language; all definitions are `binding` nodes
    inside `binding_set` children of `let_expression` or `attrset_expression`.
    We walk up to MAX_DEPTH levels deep and extract bindings whose attrpath is
    a single identifier (i.e. not a dotted path like `environment.packages`).
    Bindings whose RHS is a `function_expression` are classified as functions;
    all others are classified as constants.
    """
    from .grammar_pack import get_parser as _get_parser
    parser = _get_parser("nix")
    tree = parser.parse(source_bytes)

    symbols: list[Symbol] = []
    _walk_nix_bindings(tree.root_node, source_bytes, filename, symbols, depth=0)
    symbols.sort(key=lambda s: s.line)
    return symbols


def _walk_nix_bindings(node, source_bytes: bytes, filename: str, symbols: list, depth: int) -> None:
    """Recursively walk Nix AST, extracting bindings as symbols."""
    MAX_DEPTH = 4
    if depth > MAX_DEPTH:
        return

    for child in node.children:
        parse_budget.checkpoint()
        if child.type == "binding":
            _extract_nix_binding(child, source_bytes, filename, symbols)
        elif child.type in ("binding_set", "let_expression", "attrset_expression", "source_code"):
            _walk_nix_bindings(child, source_bytes, filename, symbols, depth + 1)


def _extract_nix_binding(node, source_bytes: bytes, filename: str, symbols: list) -> None:
    """Extract a single Nix binding as a Symbol if it has a simple (non-dotted) name."""
    attrpath_node = node.child_by_field_name("attrpath")
    expr_node = node.child_by_field_name("expression")
    if not attrpath_node or not expr_node:
        return

    # Only extract simple identifiers, skip dotted paths like `meta.description`
    name_children = [c for c in attrpath_node.children if c.is_named]
    if len(name_children) != 1 or name_children[0].type != "identifier":
        return

    name = source_bytes[name_children[0].start_byte:name_children[0].end_byte].decode("utf-8")

    kind = "function" if expr_node.type == "function_expression" else "constant"

    # Signature: binding up to (not including) the expression, + first line of RHS
    eq_end = expr_node.start_byte
    lhs = source_bytes[node.start_byte:eq_end].decode("utf-8").strip().rstrip("=").strip()
    rhs_first = source_bytes[expr_node.start_byte:expr_node.end_byte].decode("utf-8").splitlines()[0].strip()
    if len(rhs_first) > 60:
        rhs_first = rhs_first[:60] + "..."
    signature = f"{lhs} = {rhs_first}"

    # Docstring: preceding comment sibling.
    # In Nix, comments before the first binding in a binding_set appear as
    # siblings of the binding_set itself (inside let_expression), not of the
    # binding, so we also check the parent node's preceding sibling.
    docstring = ""
    comment_lines = []
    prev = node.prev_named_sibling
    while prev and prev.type == "comment":
        parse_budget.checkpoint()
        comment_lines.insert(0, source_bytes[prev.start_byte:prev.end_byte].decode("utf-8"))
        prev = prev.prev_named_sibling
    if not comment_lines and node.prev_named_sibling is None and node.parent:
        prev = node.parent.prev_named_sibling
        while prev and prev.type == "comment":
            parse_budget.checkpoint()
            comment_lines.insert(0, source_bytes[prev.start_byte:prev.end_byte].decode("utf-8"))
            prev = prev.prev_named_sibling
    if comment_lines:
        docstring = _clean_comment_markers("\n".join(comment_lines))

    sym_bytes = source_bytes[node.start_byte:node.end_byte]
    row, _ = node.start_point
    end_row, _ = node.end_point

    symbols.append(Symbol(
        id=make_symbol_id(filename, name, kind),
        file=filename,
        name=name,
        qualified_name=name,
        kind=kind,
        language="nix",
        signature=signature,
        docstring=docstring,
        parent=None,
        line=row + 1,
        end_line=end_row + 1,
        byte_offset=node.start_byte,
        byte_length=len(sym_bytes),
        content_hash=compute_content_hash(sym_bytes),
    ))


# ---------------------------------------------------------------------------
# Vue SFC custom symbol extractor
# ---------------------------------------------------------------------------

# Every node type a JS/TS grammar uses for a class. A hand walk that names one
# of them and not the others loses the rest (#698 was `abstract_class_declaration`).
_EMBEDDED_CLASS_NODE_TYPES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
_CLASS_KEYWORD_RE = re.compile(rb"\bclass\b(?![$])")
# Containers whose nested class the generic walk qualifies under the container.
_CLASS_GATE_OWNERS = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",
})

#: Where the Vue and Svelte hand walks stop recursing: every owner above, plus
#: the function EXPRESSIONS (whose classes `_EmbeddedScriptClasses` emits as
#: roots, as a `.js` file does). ⚠⚠ Derived, never listed twice: the stop list
#: was a second copy of the owner set without `method_definition` or
#: `generator_function_declaration`, so a class in `setup() {}` or
#: `function* g() {}` was published bare where a `.js` file names it `setup.K`
#: (LEDGER L-38). ⚠ The bundled grammars spell the expressions
#: `function_expression` and `generator_function`; `function` is the older
#: spelling (and the keyword leaf), kept for a grammar that still uses it.
#: Listing only `function` left function expressions walked (review).
_HAND_WALK_STOP_TYPES = _CLASS_GATE_OWNERS | frozenset({
    "arrow_function", "function_expression", "generator_function", "function",
})


class _EmbeddedScriptClasses:
    """Every top-level class of one Vue/Svelte `<script>` block, WITH its
    members, as the generic JS/TS walk publishes them (#861).

    ⚠⚠ The Vue and Svelte channels walk their script by hand and stopped at a
    class: a declaration published its name and no member, and a class
    expression (`const C = class {...}`) published a `constant` (#803's shape in
    a channel #803 never reached). A third hand-written class walk is how the
    next member form (#802's parameter properties) would go missing here again,
    so the class and everything under it come from `parse_file`, the walk a
    `.ts` file gets.

    ⚠⚠ **`emit()` publishes EVERY group the generic walk makes, once per block;
    the hand walks only SKIP what `covers()` names.** The first draft asked the
    hand walk to fetch a class by the node it held, so every spelling the hand
    walk did not recognise (`abstract class`, `export default class {}`,
    `module.exports = class {}`, `X.P = class {}`) stayed dropped. Which
    spellings are classes is the generic walk's answer, not a second copy here.

    ⚠ `parse_file` re-checks `is_language_enabled` for the SCRIPT language: with
    `vue`/`svelte` enabled and `javascript`/`typescript` disabled it returns
    nothing, `covers()` is False everywhere and the hand walk's bare-class
    fallback publishes the class name without members, as before #861.

    Rewrapped into the component file: ids keep the generic qualified names
    (`Svc#class` is the id the old branch minted), byte offsets are shifted by
    the block's start, lines by its row, and a class's parent is the component.

    ⚠ The second parse runs only when the tree the hand walk already holds has
    a class NODE. A byte test (`b"class" in script`) fired on every `classList`
    and `className`, and cost a script with no class about a quarter more
    parse time (review, 2026-09-26).
    """

    def __init__(self, script_bytes: bytes, block_start_byte: int, line_offset: int,
                 lang: str, filename: str, language: str, component_id: str, root_node=None):
        self._args = (script_bytes, block_start_byte, line_offset, lang, filename, language, component_id)
        self._root_node = root_node
        self._groups: Optional[list[tuple[Symbol, list[Symbol]]]] = None
        self._suppressed: list[Any] = []

    def _has_class_node(self) -> bool:
        # A PREFILTER only, and it may say yes too often, never no: it asks
        # for the WORD `class` and leaves every question after it to the tree.
        # An earlier draft also asked what followed the keyword and said no to
        # `class<T>`, `class /*x*/ Foo` and `class Über`, so the fix silently
        # did not apply to them (review round 3). It still rejects `classList`
        # and `className`.
        script = self._args[0]
        if b"class" not in script:
            return False
        if self._root_node is None:
            return _CLASS_KEYWORD_RE.search(script) is not None  # never a silent drop
        # The tree decides, asked only where the word occurs: the smallest node
        # over a match is the keyword token, and a real keyword's parent is a
        # class node (a comment or a string is not). A whole-tree walk here
        # cost the corpus more than the parse it gates (review round 3).
        for match in _CLASS_KEYWORD_RE.finditer(script):
            parse_budget.checkpoint()
            leaf = self._root_node.descendant_for_byte_range(match.start(), match.end())
            if leaf is None or leaf.type == "ERROR":
                return True
            in_class = leaf.parent is not None and leaf.parent.type in _EMBEDDED_CLASS_NODE_TYPES
            owned = False
            ancestor = leaf.parent
            while ancestor is not None:
                # ⚠⚠ An ERROR means this tree could not read the text, so it
                # cannot say no. A `lang="tsx"` script was read here with the
                # TYPESCRIPT grammar while `_build` parsed TSX, so a class with
                # JSX in its body was an ERROR here and a class there (review
                # round 4; the grammars match since L-39). A real syntax error,
                # or any future grammar mismatch, has the same shape.
                parse_budget.checkpoint()
                if ancestor.type == "ERROR":
                    return True
                # ⚠ Skipped ONLY where the generic walk gives a nested class an
                # owner (`f.K`, `setup.K`), which `_build` never emits as a
                # group. An arrow or function EXPRESSION is not an owner: a
                # class in one is a root there (`K#class`), so it must reach
                # `_build`.
                if ancestor.type in _CLASS_GATE_OWNERS:
                    owned = True
                ancestor = ancestor.parent
            if in_class and not owned:
                return True
        return False

    def _build(self) -> list[tuple[Symbol, list[Symbol]]]:
        script_bytes, base, line_offset, lang, filename, language, component_id = self._args
        if not self._has_class_node():
            return []
        ext = {"typescript": "ts", "tsx": "tsx"}.get(lang, "js")
        parsed = parse_file(
            script_bytes.decode("utf-8", errors="replace"),
            f"{filename}#script.{ext}", lang, source_bytes=script_bytes,
        )
        children: dict[str, list[Symbol]] = {}
        for sym in parsed:
            parse_budget.checkpoint()
            if sym.parent:
                children.setdefault(sym.parent, []).append(sym)
        def _rewrap(sym: Symbol, parent_id: str) -> Symbol:
            return dataclasses.replace(
                sym,
                id=make_symbol_id(filename, sym.qualified_name, sym.kind),
                file=filename,
                language=language,
                parent=parent_id,
                line=sym.line + line_offset,
                end_line=sym.end_line + line_offset,
                byte_offset=base + sym.byte_offset,
            )

        groups = []
        for root in parsed:
            parse_budget.checkpoint()
            if root.parent:
                continue
            if root.kind != "class" and not self._is_unbound_class_member(root):
                continue
            out = [_rewrap(root, component_id)]
            # Each child carries its rewrapped parent's id, so no lookup by
            # the (Optional) original parent is needed.
            stack = [(child, out[0].id) for child in children.get(root.id, ())]
            while stack:
                parse_budget.checkpoint()
                sym, parent_id = stack.pop(0)
                rewrapped = _rewrap(sym, parent_id)
                out.append(rewrapped)
                stack.extend((child, rewrapped.id) for child in children.get(sym.id, ()))
            groups.append((root, out))
        return groups

    def _is_unbound_class_member(self, sym: Symbol) -> bool:
        """True for a member the generic walk left without a parent because
        its class is bound to nothing: `new (class { m() {} })()`,
        `register(class {...})`, `[class {...}]` (LEDGER L-40). A `.js` file
        publishes these bare, so the script publishes them too.

        ⚠ The member KIND is not enough: an object-literal method
        (`{ run() {} }`) is also parentless in a `.js` file and is not a class
        member. The test is a `class_body` ancestor in the script's tree.
        """
        if sym.kind not in ("method", "field", "property"):
            return False
        root = self._root_node
        if root is None:
            return False
        node = root.descendant_for_byte_range(sym.byte_offset, sym.byte_offset + max(sym.byte_length, 1))
        while node is not None:
            parse_budget.checkpoint()
            if node.type == "class_body":
                return True
            node = node.parent
        return False

    def _roots(self) -> list[tuple[Symbol, list[Symbol]]]:
        if self._groups is None:
            self._groups = self._build()
        return self._groups

    @staticmethod
    def _overlaps(root: Symbol, start: int, end: int) -> bool:
        # ⚠ Overlap, not containment: the generic span may start at `export` or
        # a decorator, outside the node the hand walk holds.
        return root.byte_offset < end and root.byte_offset + root.byte_length > start

    def covers(self, node) -> bool:
        """True when a group `emit()` publishes overlaps `node` (script-relative
        bytes), so the hand walk must not publish that class a second time.
        For a class NODE the hand walk holds; a binding asks `binds`.

        ⚠ Asked BEFORE `_js_declarator_holds_a_class` at every call site: with
        no class in the script this is a lookup in an empty cached list, and
        the probe it guards ran on every binding of every script otherwise.
        """
        groups = self._roots()
        if not groups:
            return False
        return any(self._overlaps(root, node.start_byte, node.end_byte) for root, _ in groups)

    def binds(self, binder) -> bool:
        """True when a group is the class this BINDER names: its span contains
        the binder, as the generic walk spans a bound class expression from
        its binder (`const C = class {}` spans `const C = ...`, `A = class B
        {}` spans `A = ...`, `$: C = class {}` spans `C = ...`).

        ⚠⚠ Decided from the generic walk's tree, never the hand walk's. The
        hand walk read a `lang="tsx"` script with the TypeScript grammar
        until LEDGER L-39, and a syntax error still reaches it through error
        recovery, which can make a class NESTED in a JSX
        initializer the binding's value. Overlap alone then silenced
        `const e = <div onClick={() => { class K {} }} />` (review round 5),
        and a name match alone silenced `const K = <A r={() => { class K {}
        }} />` (round 6): a nested class starts AFTER its binder, whatever its
        name.
        """
        groups = self._roots()
        if not groups:
            return False
        return any(self._spans_binder(root, binder) for root, _ in groups)

    @staticmethod
    def _spans_binder(root: Symbol, binder) -> bool:
        return root.byte_offset <= binder.start_byte < root.byte_offset + root.byte_length

    def suppress(self, binder) -> None:
        """Withhold the group `binds(binder)` names: the hand walk publishes it
        as something else on purpose (a Svelte `export let` prop is an input).
        A class merely nested in the prop's default is not withheld."""
        self._suppressed.append(binder)

    def emit(self) -> list[Symbol]:
        """Every group, once, in source order, minus the suppressed ones."""
        return [
            sym
            for root, group in self._roots()
            if not any(self._spans_binder(root, b) for b in self._suppressed)
            for sym in group
        ]


# A Vue default export's options object can sit inside any of
# `_JS_EXPRESSION_WRAPPERS` -- `{...} as X`, `satisfies X`, `({...})`,
# `defineComponent({...})!`, `<X>{...}` -- and is read through them (L-43).
# ⚠⚠ ONE wrapper set, shared with the class-expression binder: this was a
# second copy of it until the review of the L-43 residue. ⚠ The wrapped
# expression is not always the first named child: a `type_assertion` puts
# its `type_arguments` first, and a comment inside a wrapper is a named
# child too, so the unwrap skips `_OPTIONS_WRAPPER_NOISE`.
_OPTIONS_WRAPPER_NOISE = frozenset({"type_arguments", "comment"})


class _CommentBefore:
    """Which comment node, if any, sits directly before a node among its siblings.

    Shared by the Vue and Svelte script walks. A comment (or a template
    substitution) counts for the next sibling unless a node other than `,`,
    a newline or a space comes between them.

    ⚠⚠ ONE pass per PARENT, never one per question (LEDGER L-115). Both walks
    asked this for every declaration by scanning the parent's children from
    the first one, so a script of N sibling declarations cost N * N child
    visits, all in Python after the parse (measurements: the ledger row).
    `tests/test_vue_svelte_comment_lookup_is_linear.py` counts the loop
    iterations at two sizes and fails on the quadratic form.

    ⚠ The table keeps its parent NODE, not only the id: a node id is an
    address, a `.vue` file can hold two script trees, and a freed tree's
    addresses are reused.
    """

    __slots__ = ("_tables",)

    def __init__(self) -> None:
        self._tables: dict[int, tuple[Any, dict[int, Any]]] = {}

    def __call__(self, n):
        parent = n.parent
        if parent is None:
            return None
        entry = self._tables.get(parent.id)
        if entry is None:
            table: dict[int, Any] = {}
            prev = None
            for c in parent.children:
                parse_budget.checkpoint()
                if prev is not None:
                    table[c.id] = prev
                if c.type in ("comment", "template_substitution"):
                    prev = c
                elif c.type not in (",", "\n", " "):
                    prev = None
            entry = (parent, table)
            self._tables[parent.id] = entry
        return entry[1].get(n.id)


def _parse_vue_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Vue Single-File Components (.vue).

    Handles both Composition API (<script setup>) and Options API (<script>):

    Composition API:
      - Component name from filename (kind=class)
      - function declarations → kind=function
      - const X = ref/reactive/computed/watch... → kind=constant
      - const props = defineProps() / defineEmits() / defineExpose() → kind=constant
      - Preceding // or /* */ comments as docstrings

    Options API:
      - Component name from filename (kind=class)
      - methods: { X() } → kind=method
      - computed: { X() } → kind=method
      - props: [...] or props: {} → kind=constant (group)
      - data() → kind=function

    Line numbers are offset to match positions in the original .vue file.
    """
    from pathlib import Path as _Path
    from .grammar_pack import get_parser as _get_parser

    vue_parser = _get_parser("vue")
    tree = vue_parser.parse(source_bytes)

    # ⚠⚠ EVERY `<script>` element, not the first (L-44). Vue 3 pairs a plain
    # `<script>` (`name`, `inheritAttrs`, a named export) with `<script
    # setup>`, which holds the component's code, and reading only the first
    # dropped whichever came second -- usually the component itself.
    script_nodes = [c for c in tree.root_node.children if c.type == "script_element"]
    if not script_nodes:
        return []

    def _script_tag(script_node) -> tuple[bool, str]:
        """(is `<script setup>`, grammar for its `lang`) of one script element."""
        is_setup = False
        lang = "javascript"
        start_tag = next((c for c in script_node.children if c.type == "start_tag"), None)
        if start_tag:
            tag_text = source_bytes[start_tag.start_byte:start_tag.end_byte].decode("utf-8", errors="replace")
            is_setup = "setup" in tag_text
            for attr in start_tag.children:
                parse_budget.checkpoint()
                if attr.type == "attribute":
                    attr_text = source_bytes[attr.start_byte:attr.end_byte].decode("utf-8", errors="replace")
                    if 'lang="ts"' in attr_text or "lang='ts'" in attr_text:
                        lang = "typescript"
                        break
                    if 'lang="tsx"' in attr_text or "lang='tsx'" in attr_text:
                        lang = "tsx"
                        break
        return is_setup, lang

    # ⚠ The walks below read `script_bytes`, `line_offset` and
    # `script_classes` at CALL time, from the loop at the end, which binds them
    # for each block before walking it.

    # Component name from filename (Vue convention: filename = component name)
    component_name = _Path(filename).stem
    symbols: list[Symbol] = []

    # Synthetic component symbol (kind=class, line=1)
    comp_sym = Symbol(
        id=make_symbol_id(filename, component_name, "class"),
        name=component_name,
        qualified_name=component_name,
        kind="class",
        language="vue",
        file=filename,
        line=1,
        end_line=source_bytes.count(b"\n") + 1,
        signature=f"component {component_name}",
        docstring="",
        summary="",
    )
    symbols.append(comp_sym)


    # Vue Composition API reactive primitives and macros
    _VUE_REACTIVE = frozenset({
        "ref", "reactive", "computed", "watch", "watchEffect",
        "readonly", "shallowRef", "shallowReactive", "toRef", "toRefs",
        "defineProps", "defineEmits", "defineExpose", "defineModel",
        "useRoute", "useRouter", "useStore",
    })

    def _node_text(n) -> str:
        return script_bytes[n.start_byte:n.end_byte].decode("utf-8", errors="replace")

    _comment_before = _CommentBefore()

    def _preceding_comment(n) -> str:
        """Return preceding // or /* */ comment text as docstring."""
        prev = _comment_before(n)
        if prev and prev.type == "comment":
            txt = _node_text(prev).strip()
            return txt.lstrip("/").lstrip("*").strip()
        return ""

    def _adjusted_line(n) -> int:
        return n.start_point[0] + line_offset + 1  # 1-based

    def _adjusted_end_line(n) -> int:
        return n.end_point[0] + line_offset + 1

    def _is_vue_reactive_call(node) -> bool:
        """Return True if node is a call_expression to a Vue reactive function."""
        if node.type not in ("call_expression", "await_expression"):
            return False
        func = node.child_by_field_name("function") or (node.children[0] if node.children else None)
        if func is None:
            return False
        name = _node_text(func).split("(")[0].split("<")[0]
        return name in _VUE_REACTIVE

    def _walk_composition(node, parent_id: Optional[str] = None):
        """Walk script AST for Composition API symbols."""
        if node.type in _EMBEDDED_CLASS_NODE_TYPES:
            # Published with its members by `script_classes.emit()` (#861).
            # Never recursed into: a class nested in a member body is the
            # generic walk's to place, not a second bare `#class` here.
            name_node = node.child_by_field_name("name")
            if node.type != "class" and name_node and not script_classes.covers(node):
                name = _node_text(name_node)
                sym = Symbol(
                    id=make_symbol_id(filename, name, "class"),
                    name=name,
                    qualified_name=name,
                    kind="class",
                    language="vue",
                    file=filename,
                    line=_adjusted_line(node),
                    end_line=_adjusted_end_line(node),
                    signature=f"class {name}",
                    docstring=_preceding_comment(node),
                    summary="",
                    parent=comp_sym.id,
                )
                symbols.append(sym)
            return  # don't recurse into class body

        elif node.type == "function_declaration":
            name_node = node.child_by_field_name("name")
            if name_node:
                name = _node_text(name_node)
                params = node.child_by_field_name("parameters")
                ret = node.child_by_field_name("return_type")
                sig = f"function {name}{_node_text(params) if params else '()'}"
                if ret:
                    sig += _node_text(ret)
                sym = Symbol(
                    id=make_symbol_id(filename, name, "function"),
                    name=name,
                    qualified_name=f"{component_name}.{name}",
                    kind="function",
                    language="vue",
                    file=filename,
                    line=_adjusted_line(node),
                    end_line=_adjusted_end_line(node),
                    signature=sig,
                    docstring=_preceding_comment(node),
                    summary="",
                    parent=comp_sym.id,
                )
                symbols.append(sym)

        elif node.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
            # TypeScript type-level declarations
            name_node = node.child_by_field_name("name")
            if name_node:
                name = _node_text(name_node)
                sym = Symbol(
                    id=make_symbol_id(filename, name, "type"),
                    name=name,
                    qualified_name=name,
                    kind="type",
                    language="vue",
                    file=filename,
                    line=_adjusted_line(node),
                    end_line=_adjusted_end_line(node),
                    signature=_node_text(node).split("{")[0].strip(),
                    docstring=_preceding_comment(node),
                    summary="",
                    parent=comp_sym.id,
                )
                symbols.append(sym)
            return

        elif node.type in ("lexical_declaration", "variable_declaration"):
            # ⚠⚠ EVERY binding, not only the ones whose right-hand side is a Vue
            # reactive or macro call. That gate dropped `let count = 0`,
            # `const MAX = 5` and `var legacy = 1`, so a component indexed with
            # its name and the `defineProps` result alone (#752).
            #
            # ⚠ The KEYWORD decides the kind, asked of the shared
            # `js_binding_is_constant` (#741) rather than hardcoded `constant`
            # here -- this was the third extractor deciding it independently.
            if not js_binding_is_member(node):
                return
            kind = "constant" if js_binding_is_constant(node) else "variable"
            for decl in node.children:
                parse_budget.checkpoint()
                if decl.type != "variable_declarator":
                    continue
                name_node = decl.child_by_field_name("name")
                if name_node is None:
                    continue
                if script_classes.binds(name_node) and _js_declarator_holds_a_class(decl):
                    # `const C = class {...}` declares a CLASS, as in a `.js`
                    # file since #803, never a `constant` beside it (#861).
                    continue
                if _js_value_is_a_function(decl):
                    # A function, as `_extract_variable_function` publishes it
                    # from a `.js` file (L-42). A destructured name is not.
                    fname = _variable_function_name(decl, script_bytes)
                    if fname is not None:
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, fname, "function"),
                            name=fname,
                            qualified_name=f"{component_name}.{fname}",
                            kind="function",
                            language="vue",
                            file=filename,
                            line=_adjusted_line(decl),
                            end_line=_adjusted_end_line(decl),
                            signature=_node_text(node).split("\n")[0].rstrip("{").strip(),
                            docstring=_preceding_comment(node),
                            summary="",
                            parent=comp_sym.id,
                        ))
                    continue
                sig = _node_text(node).split("\n")[0].rstrip("{").strip()
                for name in _js_binding_pattern_names(name_node, script_bytes):
                    parse_budget.checkpoint()
                    sym = Symbol(
                        id=make_symbol_id(filename, name, kind),
                        name=name,
                        qualified_name=f"{component_name}.{name}",
                        kind=kind,
                        language="vue",
                        file=filename,
                        line=_adjusted_line(decl),
                        end_line=_adjusted_end_line(decl),
                        signature=sig,
                        docstring=_preceding_comment(node),
                        summary="",
                        parent=comp_sym.id,
                    )
                    symbols.append(sym)

        # Recurse (but not into function or method bodies to avoid inner
        # helpers; `_HAND_WALK_STOP_TYPES`, L-38)
        skip_recurse = node.type in _HAND_WALK_STOP_TYPES
        if not skip_recurse:
            for child in node.children:
                parse_budget.checkpoint()
                _walk_composition(child, parent_id)

    def _walk_options(node):
        """Walk script AST for Options API export default { ... }."""
        # Find: export_statement > object (the options object)
        if node.type == "export_statement":
            for c in node.children:
                # `export default {...} as X` / `satisfies X` / `({...})`: the
                # options sit INSIDE the wrapper (L-43, review round 1).
                parse_budget.checkpoint()
                while c is not None and c.type in _JS_EXPRESSION_WRAPPERS:
                    parse_budget.checkpoint()
                    c = next((n for n in c.named_children if n.type not in _OPTIONS_WRAPPER_NOISE), None)
                if c is None:
                    continue
                if c.type == "object":
                    _extract_options_object(c)
                elif c.type == "call_expression":
                    # `export default defineComponent({...})`: the options are
                    # the call's object ARGUMENT. The call node itself has no
                    # `pair` children, so passing it published nothing and a
                    # `defineComponent` script lost its methods (L-43).
                    args = c.child_by_field_name("arguments")
                    for a in args.children if args is not None else ():
                        parse_budget.checkpoint()
                        if a.type == "object":
                            _extract_options_object(a)
                            break
            return
        for child in node.children:
            parse_budget.checkpoint()
            _walk_options(child)

    def _emit_options_data(node):
        symbols.append(Symbol(
            id=make_symbol_id(filename, "data", "function"),
            name="data",
            qualified_name=f"{component_name}.data",
            kind="function",
            language="vue",
            file=filename,
            line=_adjusted_line(node),
            end_line=_adjusted_end_line(node),
            signature="data()",
            docstring=_preceding_comment(node),
            summary="",
            parent=comp_sym.id,
        ))

    def _extract_options_object(obj_node):
        """Extract methods/computed/props/data from Options API object."""
        for pair in obj_node.children:
            parse_budget.checkpoint()
            if pair.type == "method_definition":
                # `data() { return {...} }`, the usual spelling, is a METHOD
                # DEFINITION, not a `pair`; only `data: () => ...` was read
                # (L-43, review round 1).
                name_node = pair.child_by_field_name("name")
                if name_node is not None and _node_text(name_node).strip("\"'") == "data":
                    _emit_options_data(pair)
                continue
            if pair.type != "pair":
                continue
            key_node = pair.child_by_field_name("key")
            val_node = pair.child_by_field_name("value")
            if key_node is None or val_node is None:
                continue
            key = _node_text(key_node).strip("\"'")

            if key in ("methods", "computed") and val_node.type == "object":
                for method_pair in val_node.children:
                    parse_budget.checkpoint()
                    if method_pair.type in ("pair", "method_definition"):
                        mkey = method_pair.child_by_field_name("key") or method_pair.child_by_field_name("name")
                        if mkey:
                            mname = _node_text(mkey).strip("\"'")
                            sym = Symbol(
                                id=make_symbol_id(filename, mname, "method"),
                                name=mname,
                                qualified_name=f"{component_name}.{mname}",
                                kind="method",
                                language="vue",
                                file=filename,
                                line=_adjusted_line(method_pair),
                                end_line=_adjusted_end_line(method_pair),
                                signature=f"{key}.{mname}()",
                                docstring=_preceding_comment(method_pair),
                                summary="",
                                parent=comp_sym.id,
                            )
                            symbols.append(sym)

            elif key == "props":
                sym = Symbol(
                    id=make_symbol_id(filename, "props", "constant"),
                    name="props",
                    qualified_name=f"{component_name}.props",
                    kind="constant",
                    language="vue",
                    file=filename,
                    line=_adjusted_line(pair),
                    end_line=_adjusted_end_line(pair),
                    signature=f"props: {_node_text(val_node)[:60]}",
                    docstring="",
                    summary="",
                    parent=comp_sym.id,
                )
                symbols.append(sym)

            elif key == "data" and val_node.type in _VARIABLE_FUNCTION_TYPES | {"function"}:
                # `function_expression` is how the bundled grammar spells
                # `function () {}`; `function` is the keyword (the L-38 stale
                # spelling), kept for an older grammar.
                _emit_options_data(pair)

    # Dispatch. ⚠⚠ BOTH walks on a plain `<script>`, never one or the other
    # (L-36). The composition walk used to run only when the options walk found
    # nothing, so an Options API script lost every function, binding and type
    # declared beside its options object. The two cannot publish the same node:
    # the options walk reads only the options object's pairs, and the
    # composition walk emits only declarations and stops at every method and
    # function body (`_HAND_WALK_STOP_TYPES`), which is where the options
    # object keeps its code.
    for script_node in script_nodes:
        # A `<script src="...">` has no text to read; it must not end the
        # parse (it used to return [] and hide the other block, L-44).
        parse_budget.checkpoint()
        raw_node = next((c for c in script_node.children if c.type == "raw_text"), None)
        if raw_node is None:
            continue
        is_setup, lang = _script_tag(script_node)
        script_bytes = source_bytes[raw_node.start_byte:raw_node.end_byte]
        line_offset = raw_node.start_point[0]  # rows are 0-based
        # Re-parse script content with the JS/TS parser. ⚠ `tsx` is its own
        # grammar: read as TypeScript, JSX is an ERROR and recovery drops the
        # declarations around it (LEDGER L-39).
        sub_tree = _get_parser(lang).parse(script_bytes)
        script_classes = _EmbeddedScriptClasses(
            script_bytes, raw_node.start_byte, line_offset, lang, filename, "vue", comp_sym.id,
            root_node=sub_tree.root_node,
        )
        if not is_setup:
            _walk_options(sub_tree.root_node)
        _walk_composition(sub_tree.root_node)
        symbols.extend(script_classes.emit())

    return symbols


# Svelte 5 runes — magic $-prefixed compiler functions.  A rune call on the RHS
# of a declaration marks reactive state / props (surfaced as kind=constant).
_SVELTE_RUNES = frozenset({
    "$state", "$derived", "$props", "$bindable",
    "$effect", "$inspect", "$host",
})


def _parse_svelte_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Svelte single-file components (.svelte).

    Mirrors _parse_vue_symbols: the bundled tree-sitter ``svelte`` grammar
    produces the same ``document → script_element → start_tag/raw_text/end_tag``
    structure as Vue, so each ``<script>`` block's ``raw_text`` is re-parsed with
    the JS/TS parser and walked for top-level declarations.

    Surfaces (all parented to a synthetic component symbol):
      - Component name from filename (kind=class)
      - top-level function / class / interface|type|enum declarations
      - Svelte 5 runes: ``let x = $state(...)`` / ``$derived(...)`` → kind=constant,
        plus destructured ``let { a, b } = $props()`` → each name (kind=constant)
      - Svelte 4 props: ``export let name`` / ``export const x`` → kind=constant
      - Svelte 4 reactive labels: ``$: doubled = count * 2`` → kind=constant

    Svelte allows an instance ``<script>`` plus a module
    ``<script context="module">`` / ``<script module>``; both blocks are parsed,
    each with its own line offset.  Line numbers are offset to match positions in
    the original ``.svelte`` file (line-based offsets, no byte_offset/content_hash,
    exactly like Vue).
    """
    from pathlib import Path as _Path

    from .grammar_pack import get_parser as _get_parser

    svelte_parser = _get_parser("svelte")
    tree = svelte_parser.parse(source_bytes)

    # Every top-level <script> element (instance + optional module block).
    script_nodes = [c for c in tree.root_node.children if c.type == "script_element"]
    if not script_nodes:
        return []

    # Component name from filename (Svelte convention: filename = component name).
    component_name = _Path(filename).stem
    symbols: list[Symbol] = []

    # Synthetic component symbol (kind=class, line=1).
    comp_sym = Symbol(
        id=make_symbol_id(filename, component_name, "class"),
        name=component_name,
        qualified_name=component_name,
        kind="class",
        language="svelte",
        file=filename,
        line=1,
        end_line=source_bytes.count(b"\n") + 1,
        signature=f"component {component_name}",
        docstring="",
        summary="",
    )
    symbols.append(comp_sym)

    def _script_lang(script_node) -> str:
        """Detect the script language from a lang="ts"/"tsx" attribute."""
        lang = "javascript"
        start_tag = next((c for c in script_node.children if c.type == "start_tag"), None)
        if start_tag:
            for attr in start_tag.children:
                parse_budget.checkpoint()
                if attr.type != "attribute":
                    continue
                attr_text = source_bytes[attr.start_byte:attr.end_byte].decode("utf-8", errors="replace")
                if 'lang="ts"' in attr_text or "lang='ts'" in attr_text:
                    return "typescript"
                if 'lang="tsx"' in attr_text or "lang='tsx'" in attr_text:
                    return "tsx"
        return lang

    def _parse_block(raw_node, lang: str) -> None:
        """Re-parse one <script> block's raw_text with the JS/TS parser and walk it."""
        script_bytes = source_bytes[raw_node.start_byte:raw_node.end_byte]
        line_offset = raw_node.start_point[0]  # rows are 0-based

        # ⚠ `tsx` is its own grammar (LEDGER L-39); see `_parse_vue_symbols`.
        sub_parser = _get_parser(lang)
        sub_tree = sub_parser.parse(script_bytes)
        script_classes = _EmbeddedScriptClasses(
            script_bytes, raw_node.start_byte, line_offset, lang, filename, "svelte", comp_sym.id,
            root_node=sub_tree.root_node,
        )

        def _node_text(n) -> str:
            return script_bytes[n.start_byte:n.end_byte].decode("utf-8", errors="replace")

        _comment_before = _CommentBefore()

        def _preceding_comment(n) -> str:
            """Return preceding // or /* */ comment text as docstring."""
            prev = _comment_before(n)
            if prev and prev.type == "comment":
                txt = _node_text(prev).strip()
                return txt.lstrip("/").lstrip("*").strip()
            return ""

        def _adjusted_line(n) -> int:
            return n.start_point[0] + line_offset + 1  # 1-based

        def _adjusted_end_line(n) -> int:
            return n.end_point[0] + line_offset + 1

        def _first_line(n) -> str:
            return _node_text(n).split("\n")[0].rstrip("{").strip()

        def _rune_name(call_node) -> Optional[str]:
            """Return the rune ($state/$derived/...) a call resolves to, else None.

            Strips a trailing ``.by`` / ``.raw`` member ($derived.by, $state.raw)
            plus any generic/argument suffix from the callee text.
            """
            if call_node is None or call_node.type not in ("call_expression", "await_expression"):
                return None
            func = call_node.child_by_field_name("function") or (
                call_node.children[0] if call_node.children else None
            )
            if func is None:
                return None
            name = _node_text(func).split("(")[0].split("<")[0].strip()
            if "." in name:  # $derived.by / $state.raw → base rune
                name = name.split(".")[0]
            return name if name in _SVELTE_RUNES else None

        def _destructured_names(obj_pattern) -> list[str]:
            """Named props from an object-destructuring pattern (`let { a, b=1 } = $props()`)."""
            out: list[str] = []
            for c in obj_pattern.children:
                parse_budget.checkpoint()
                if c.type == "shorthand_property_identifier_pattern":
                    out.append(_node_text(c))
                elif c.type == "object_assignment_pattern":
                    left = c.child_by_field_name("left") or (c.children[0] if c.children else None)
                    if left is not None and left.type == "shorthand_property_identifier_pattern":
                        out.append(_node_text(left))
                elif c.type == "pair_pattern":  # `name: local` → the prop name is the key
                    key = c.child_by_field_name("key")
                    if key is not None:
                        out.append(_node_text(key).strip("\"'"))
                # rest_pattern (...rest) is not a named prop → skip
            return [n for n in out if n.isidentifier()]

        def _emit_const(name: str, line_node, doc_node, signature: str, kind: str = "constant") -> None:
            symbols.append(Symbol(
                id=make_symbol_id(filename, name, kind),
                name=name,
                qualified_name=f"{component_name}.{name}",
                kind=kind,
                language="svelte",
                file=filename,
                line=_adjusted_line(line_node),
                end_line=_adjusted_end_line(line_node),
                signature=signature[:120],
                docstring=_preceding_comment(doc_node),
                summary="",
                parent=comp_sym.id,
            ))

        def _walk(node):
            if node.type in _EMBEDDED_CLASS_NODE_TYPES:
                # Published with its members by `script_classes.emit()` (#861).
                name_node = node.child_by_field_name("name")
                if node.type != "class" and name_node and not script_classes.covers(node):
                    name = _node_text(name_node)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, name, "class"),
                        name=name,
                        qualified_name=name,
                        kind="class",
                        language="svelte",
                        file=filename,
                        line=_adjusted_line(node),
                        end_line=_adjusted_end_line(node),
                        signature=f"class {name}",
                        docstring=_preceding_comment(node),
                        summary="",
                        parent=comp_sym.id,
                    ))
                return  # don't recurse into class body

            elif node.type == "function_declaration":
                name_node = node.child_by_field_name("name")
                if name_node:
                    name = _node_text(name_node)
                    params = node.child_by_field_name("parameters")
                    ret = node.child_by_field_name("return_type")
                    sig = f"function {name}{_node_text(params) if params else '()'}"
                    if ret:
                        sig += _node_text(ret)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, name, "function"),
                        name=name,
                        qualified_name=f"{component_name}.{name}",
                        kind="function",
                        language="svelte",
                        file=filename,
                        line=_adjusted_line(node),
                        end_line=_adjusted_end_line(node),
                        signature=sig,
                        docstring=_preceding_comment(node),
                        summary="",
                        parent=comp_sym.id,
                    ))
                # fall through to the recurse guard (won't recurse into the body)

            elif node.type in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    name = _node_text(name_node)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, name, "type"),
                        name=name,
                        qualified_name=name,
                        kind="type",
                        language="svelte",
                        file=filename,
                        line=_adjusted_line(node),
                        end_line=_adjusted_end_line(node),
                        signature=_node_text(node).split("{")[0].strip(),
                        docstring=_preceding_comment(node),
                        summary="",
                        parent=comp_sym.id,
                    ))
                return

            elif node.type == "export_statement":
                # Svelte 4 props: `export let name` / `export const x = ...`
                inner = next(
                    (c for c in node.children if c.type in ("lexical_declaration", "variable_declaration")),
                    None,
                )
                if inner is not None:
                    # ⚠⚠ `export let` is a PROP and `export const` is not. The
                    # parent assigns a prop, so it is the most mutable binding
                    # in the file and `constant` is the one kind it cannot be
                    # (#752); an `export const` is a readonly export Svelte does
                    # not let the parent set, so it stays a `constant`. The same
                    # keyword authority decides both (#741).
                    # ⚠ A prop is declared by a PLAIN IDENTIFIER. Svelte does
                    # not treat `export let { p1, p2 } = obj` as declaring two
                    # props -- it is an exported destructuring, so it keeps the
                    # kind its keyword implies. Deciding per DECLARATOR rather
                    # than per statement is what tells them apart.
                    keyword_kind = "constant" if js_binding_is_constant(inner) else "variable"
                    for decl in inner.children:
                        parse_budget.checkpoint()
                        if decl.type != "variable_declarator":
                            continue
                        name_node = decl.child_by_field_name("name")
                        if name_node is None:
                            continue
                        # ⚠⚠ A function-valued declarator is NOT skipped here.
                        # The JS binder declines one because
                        # `_extract_variable_function` owns it and emits it as a
                        # `function`; this walker has NO such branch --
                        # `arrow_function` is in `skip_recurse` -- so skipping it
                        # DROPS the symbol entirely. That is what the first draft
                        # did, and it silently unindexed
                        # `export const load = async () => {}`, a SvelteKit
                        # module's whole API, in the PR that exists to close
                        # absences. Borrowing a guard also borrows the owner it
                        # assumes.
                        is_prop = name_node.type == "identifier" and keyword_kind == "variable"
                        if script_classes.binds(name_node) and _js_declarator_holds_a_class(decl):
                            if is_prop:
                                # ⚠ A prop is an INPUT: the class is only its
                                # default, so it stays a `property` and its
                                # members are not published (#861).
                                script_classes.suppress(name_node)
                            else:
                                continue
                        for pname in _js_binding_pattern_names(name_node, script_bytes):
                            parse_budget.checkpoint()
                            _emit_const(
                                pname, decl, node, _first_line(node),
                                kind="property" if is_prop else keyword_kind,
                            )
                    return
                # `export function` / `export class` → recurse so the declaration
                # branch above handles the wrapped node.

            elif node.type in ("lexical_declaration", "variable_declaration"):
                # ⚠⚠ EVERY binding, not only the framework shapes. This branch
                # required a rune on the right-hand side, so `let count = 0`,
                # `const MAX = 5` and `var legacy = 1` fell through and a
                # component indexed with its name and nothing else (#752).
                #
                # ⚠ The KEYWORD decides the kind, asked of the shared
                # `js_binding_is_constant` -- `$state` is reached by `let` and
                # `$derived` by `const`, so a per-rune table would be a fourth
                # transcription of #741's rule.
                if not js_binding_is_member(node):
                    return
                kind = "constant" if js_binding_is_constant(node) else "variable"
                for decl in node.children:
                    parse_budget.checkpoint()
                    if decl.type != "variable_declarator":
                        continue
                    name_node = decl.child_by_field_name("name")
                    if name_node is None:
                        continue
                    if script_classes.binds(name_node) and _js_declarator_holds_a_class(decl):
                        # `const C = class {...}` declares a CLASS (#803, #861).
                        continue
                    if _js_value_is_a_function(decl):
                        # A function, as `_extract_variable_function` publishes
                        # it from a `.js` file (L-42); it was DROPPED here for
                        # this extractor's whole life, because `arrow_function`
                        # is in `skip_recurse` and no other branch emits it. A
                        # destructured name is not a function. ⚠ The EXPORT
                        # branch keeps its own rule: there `export const load =
                        # async () => {}` has been a `constant` since #752, and
                        # `export let` is a prop.
                        fname = _variable_function_name(decl, script_bytes)
                        if fname is not None:
                            symbols.append(Symbol(
                                id=make_symbol_id(filename, fname, "function"),
                                name=fname,
                                qualified_name=f"{component_name}.{fname}",
                                kind="function",
                                language="svelte",
                                file=filename,
                                line=_adjusted_line(decl),
                                end_line=_adjusted_end_line(decl),
                                signature=_first_line(node),
                                docstring=_preceding_comment(node),
                                summary="",
                                parent=comp_sym.id,
                            ))
                        continue
                    val_node = decl.child_by_field_name("value")
                    rune = _rune_name(val_node)
                    if rune == "$props" and name_node.type == "object_pattern":
                        # ⚠⚠ `let { a, b } = $props()` asks a DIFFERENT question
                        # than a binding walk, which is why `_destructured_names`
                        # stays rather than collapsing into
                        # `_js_binding_pattern_names`: the prop a parent passes
                        # is the KEY of `{ name: local }`, where the binding is
                        # the value, and `...rest` binds a name but names no
                        # prop. Same nodes, opposite sides.
                        for pname in _destructured_names(name_node):
                            parse_budget.checkpoint()
                            _emit_const(pname, decl, node, f"{pname} = {rune}()", kind="property")
                        continue
                    # `let props = $props()` binds the whole input object, so it
                    # is a declared input under any spelling.
                    bind_kind = "property" if rune == "$props" else kind
                    for pname in _js_binding_pattern_names(name_node, script_bytes):
                        parse_budget.checkpoint()
                        signature = f"{pname} = {rune}()" if rune else _first_line(node)
                        _emit_const(pname, decl, node, signature, kind=bind_kind)

            elif node.type == "labeled_statement":
                # Svelte 4 reactive declaration: `$: doubled = count * 2`
                label = node.children[0] if node.children else None
                if label is not None and label.type == "statement_identifier" and _node_text(label) == "$":
                    for stmt in node.children:
                        parse_budget.checkpoint()
                        if stmt.type != "expression_statement":
                            continue
                        for expr in stmt.children:
                            parse_budget.checkpoint()
                            if expr.type != "assignment_expression":
                                continue
                            left = expr.child_by_field_name("left") or (
                                expr.children[0] if expr.children else None
                            )
                            right = expr.child_by_field_name("right")
                            if left is not None and script_classes.binds(left) and _js_value_is_a_class(right):
                                # `$: C = class {...}` is a CLASS, published by
                                # `emit()`, never a `constant` beside it (#803, #861).
                                continue
                            if left is not None and left.type == "identifier":
                                _emit_const(_node_text(left), node, node, _first_line(node))
                return  # a reactive block's body is glue, not indexable declarations

            # Recurse (but not into function or method bodies, to avoid inner
            # helpers; `_HAND_WALK_STOP_TYPES`, L-38).
            skip_recurse = node.type in _HAND_WALK_STOP_TYPES
            if not skip_recurse:
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child)

        _walk(sub_tree.root_node)
        symbols.extend(script_classes.emit())

    for script_node in script_nodes:
        parse_budget.checkpoint()
        raw_node = next((c for c in script_node.children if c.type == "raw_text"), None)
        if raw_node is None:
            continue
        _parse_block(raw_node, _script_lang(script_node))

    return symbols


# ---------------------------------------------------------------------------
# EJS (Embedded JavaScript Templates) custom symbol extractor
# ---------------------------------------------------------------------------

import re as _re

# Matches JS function declarations inside <% %> scriptlet blocks
_EJS_SCRIPTLET_RE = _re.compile(r"<%[-_]?(.*?)[-_]?%>", _re.DOTALL)
_EJS_FUNC_RE = _re.compile(
    r"(?:async\s+)?function\s+(\w+)\s*\(([^)]*)\)", _re.MULTILINE
)
_EJS_INCLUDE_RE = _re.compile(
    r"""<%[-_]?\s*include\s*\(\s*['"]([^'"]+)['"]\s*[,)]""", _re.MULTILINE
)


def _parse_ejs_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from EJS (Embedded JavaScript Template) files.

    Since no tree-sitter grammar exists for EJS, extraction uses regex:
    - One synthetic "template" symbol per file (guarantees text-search indexing)
    - JS function definitions found inside <% %> scriptlet blocks
    - <%- include('partial') %> calls as import symbols

    Line numbers are 1-based and match positions in the .ejs file.
    """
    content = source_bytes.decode("utf-8", errors="replace")
    lines = content.splitlines()

    # Build a byte-offset → line-number lookup
    line_starts: list[int] = []
    offset = 0
    for line in lines:
        parse_budget.checkpoint()
        line_starts.append(offset)
        offset += len(line.encode("utf-8")) + 1  # +1 for \n

    def offset_to_line(byte_pos: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            parse_budget.checkpoint()
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= byte_pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    import os as _os
    template_name = _os.path.splitext(_os.path.basename(filename))[0]
    symbols: list[Symbol] = []

    # Synthetic template symbol — ensures the file is stored for text search
    sym_bytes = source_bytes
    symbols.append(Symbol(
        id=make_symbol_id(filename, template_name, "template"),
        file=filename,
        name=template_name,
        qualified_name=template_name,
        kind="template",
        language="ejs",
        signature=f"template {template_name}",
        docstring="",
        parent=None,
        line=1,
        end_line=len(lines),
        byte_offset=0,
        byte_length=len(sym_bytes),
        content_hash=compute_content_hash(sym_bytes),
    ))

    # Extract JS functions from scriptlet blocks
    for scriptlet_match in _EJS_SCRIPTLET_RE.finditer(content):
        parse_budget.checkpoint()
        scriptlet_text = scriptlet_match.group(1)
        scriptlet_start = scriptlet_match.start()
        for func_match in _EJS_FUNC_RE.finditer(scriptlet_text):
            parse_budget.checkpoint()
            name = func_match.group(1)
            params = func_match.group(2).strip()
            byte_pos = scriptlet_start + func_match.start()
            line_no = offset_to_line(byte_pos)
            sig = f"function {name}({params})"
            chunk = sig.encode("utf-8")
            symbols.append(Symbol(
                id=make_symbol_id(filename, name, "function"),
                file=filename,
                name=name,
                qualified_name=name,
                kind="function",
                language="ejs",
                signature=sig,
                docstring="",
                parent=None,
                line=line_no,
                end_line=line_no,
                byte_offset=byte_pos,
                byte_length=len(chunk),
                content_hash=compute_content_hash(chunk),
            ))

    # Extract include references as import symbols
    seen_includes: set[str] = set()
    for inc_match in _EJS_INCLUDE_RE.finditer(content):
        parse_budget.checkpoint()
        partial = inc_match.group(1)
        if partial in seen_includes:
            continue
        seen_includes.add(partial)
        line_no = offset_to_line(inc_match.start())
        sig = f"include('{partial}')"
        chunk = sig.encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, partial, "import"),
            file=filename,
            name=partial,
            qualified_name=partial,
            kind="import",
            language="ejs",
            signature=sig,
            docstring="",
            parent=None,
            line=line_no,
            end_line=line_no,
            byte_offset=inc_match.start(),
            byte_length=len(chunk),
            content_hash=compute_content_hash(chunk),
        ))

    return symbols


# ---------------------------------------------------------------------------
# ASP.NET Web Forms (.aspx / .ascx / .master / .asax) custom symbol extractor
# ---------------------------------------------------------------------------

# Bytes patterns so match offsets are byte offsets; `\x80-\xff` lets names hold
# non-ASCII UTF-8, since `\w` is ASCII-only on bytes.
# The `\b` and the lookbehind keep a long run of name characters from being
# re-read from every position (see `_ASPX_DIRECTIVE` in imports.py).
_ASPX_DIRECTIVE_RE = re.compile(rb"<%@\s*(\w+)\b((?:[^%<]|%(?!>)|<(?!%))*)%>", re.DOTALL)
# Double-quoted, single-quoted or unquoted, as ASP.NET's parser accepts (see
# `_ASPX_VALUE` in imports.py): an unquoted value ends at a delimiter, and in a
# tag also at the `/` of `/>`.
_ASPX_ATTR_NAME_RE = rb"(?<![\w\x80-\xff:.\-])([\w\x80-\xff][\w\x80-\xff:.\-]*)\s*=\s*"
_ASPX_ATTR_RE = re.compile(
    _ASPX_ATTR_NAME_RE + rb"""(?:"([^"]*)"|'([^']*)'|([^\s"'<>%=]+)(?=\s|$))"""
)
_ASPX_TAG_ATTR_RE = re.compile(
    _ASPX_ATTR_NAME_RE + rb"""(?:"([^"]*)"|'([^']*)'|([^\s"'<>%=/]+)(?=[\s/>]|$))"""
)
# Any tag prefix: <%@ Register TagPrefix= %> lets a project define its own.
# Attributes may hold quoted HTML (`ErrorMessage="<br>..."`) or an inline
# `<%...%>`; outside those nothing crosses a bare `<`, so an unclosed tag fails
# fast instead of scanning to EOF.
_ASPX_INLINE_BLOCK = rb"<%(?:[^%<]|%(?!>)|<(?!%))*%>"
_ASPX_CONTROL_RE = re.compile(
    rb"<(\w+):(\w+)\b((?:\"[^\"]*\"|'[^']*'|" + _ASPX_INLINE_BLOCK + rb"|[^<>\"'])*)>",
    re.IGNORECASE,
)
_ASPX_INLINE_BLOCK_RE = re.compile(_ASPX_INLINE_BLOCK)


def _aspx_tag_attr_pairs(raw: bytes) -> list[tuple[bytes, bytes]]:
    """(name, value) for each attribute of one tag, left to right.

    One pass consumes each quoted value whole, so `ToolTip="set runat=server"`
    opens no gate; inline blocks are blanked first so their quotes cannot shift
    the pass (see `_aspx_tag_attrs` in imports.py).
    """
    blanked = _ASPX_INLINE_BLOCK_RE.sub(b" ", raw)
    return [(k, dq or sq or bare) for k, dq, sq, bare in _ASPX_TAG_ATTR_RE.findall(blanked)]


def _aspx_runat_server(pairs: list[tuple[bytes, bytes]]) -> bool:
    return any(k.lower() == b"runat" and v.lower() == b"server" for k, v in pairs)


# `</script\b[^<>]*>`, not `</script>`, to satisfy CodeQL py/bad-tag-filter.
_ASPX_SCRIPT_OPEN_TAG_RE = re.compile(rb"<script\b([^<>]*)>", re.IGNORECASE)
_ASPX_SCRIPT_OPEN_RE = re.compile(rb"<script\b", re.IGNORECASE)
_ASPX_SCRIPT_CLOSE_RE = re.compile(rb"</script\b[^<>]*>", re.IGNORECASE)


def _aspx_server_scripts(source_bytes: bytes):
    """Yield ``(body_start, body)`` for each closed `<script runat="server">`.

    The body stops at the next `<script`, so an unclosed one yields nothing.
    A scan, not one pattern: as a single regex, every `runat="server"` in an
    open tag was a place to retry from, and each retry re-read the body to
    the end of the file (17 s at 200 KB, in a call no parse budget interrupts;
    review of #1012). Here the close is looked for only up to the next
    `<script`, so each byte is read a bounded number of times.
    """
    pos = 0
    while True:
        parse_budget.checkpoint()
        opened = _ASPX_SCRIPT_OPEN_TAG_RE.search(source_bytes, pos)
        if opened is None:
            return
        pos = opened.end()
        if not _aspx_runat_server(_aspx_tag_attr_pairs(opened.group(1))):
            continue
        following = _ASPX_SCRIPT_OPEN_RE.search(source_bytes, pos)
        limit = following.start() if following else len(source_bytes)
        closed = _ASPX_SCRIPT_CLOSE_RE.search(source_bytes, pos, limit)
        if closed is None:
            continue
        yield pos, source_bytes[pos:closed.start()]
        pos = closed.end()


_ASPX_CODE_ATTRS = ("codebehind", "codefile", "src")

_ASPX_KIND_BY_DIRECTIVE = {
    "page": "page",
    "control": "control",
    "master": "master",
    "application": "application",
    "webservice": "webservice",
    "webhandler": "webhandler",
}


def _parse_aspx_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from ASP.NET Web Forms markup.

    `On*=` handler names are references to codebehind methods, not definitions,
    so they are not emitted as symbols.
    """
    from pathlib import Path as _Path

    stem = _Path(filename).name
    view_name = stem.rsplit(".", 1)[0] if "." in stem else stem
    newlines = [i for i, b in enumerate(source_bytes) if b == 0x0A]
    total_lines = len(newlines) + 1
    symbols: list[Symbol] = []

    def _text(raw: bytes) -> str:
        return raw.decode("utf-8", errors="replace")

    def _attrs(raw: bytes) -> dict[str, str]:
        return {
            _text(k).lower(): _text(dq or sq or bare)
            for k, dq, sq, bare in _ASPX_ATTR_RE.findall(raw)
        }

    def _line_for_offset(offset: int) -> int:
        return bisect.bisect_left(newlines, offset) + 1

    doc_kind = "page"
    directive_attrs: dict[str, str] = {}
    for m in _ASPX_DIRECTIVE_RE.finditer(source_bytes):
        parse_budget.checkpoint()
        name = _text(m.group(1)).lower()
        if name in _ASPX_KIND_BY_DIRECTIVE:
            doc_kind = _ASPX_KIND_BY_DIRECTIVE[name]
            directive_attrs = _attrs(m.group(2))
            break

    page_symbol = Symbol(
        id=make_symbol_id(filename, view_name, "class"),
        file=filename,
        name=view_name,
        qualified_name=directive_attrs.get("inherits", view_name),
        kind="class",
        language="aspx",
        signature=f"{doc_kind} {view_name}",
        line=1,
        end_line=total_lines,
        byte_offset=0,
        byte_length=len(source_bytes),
        content_hash=compute_content_hash(source_bytes),
    )
    symbols.append(page_symbol)
    page_id = page_symbol.id

    inherits = directive_attrs.get("inherits", "")
    code_file = next(
        (directive_attrs[a] for a in _ASPX_CODE_ATTRS if a in directive_attrs), ""
    )
    if inherits or code_file:
        detail = " ".join(
            part
            for part in (
                f'Inherits="{inherits}"' if inherits else "",
                f'CodeBehind="{code_file}"' if code_file else "",
            )
            if part
        )
        symbols.append(
            Symbol(
                id=make_symbol_id(filename, f"{view_name}.codebehind", "constant"),
                file=filename,
                name=inherits or code_file,
                qualified_name=inherits or code_file,
                kind="constant",
                language="aspx",
                signature=f"<%@ {doc_kind.title()} {detail} %>",
                parent=page_id,
                line=1,
                end_line=1,
                byte_offset=0,
                byte_length=0,
                content_hash="",
            )
        )

    seen_ids: set[str] = set()
    for m in _ASPX_CONTROL_RE.finditer(source_bytes):
        parse_budget.checkpoint()
        pairs = _aspx_tag_attr_pairs(m.group(3) or b"")
        if not _aspx_runat_server(pairs):
            continue
        attrs = {_text(k).lower(): _text(v) for k, v in pairs}
        control_id = attrs.get("id")
        if not control_id or control_id in seen_ids:
            continue
        seen_ids.add(control_id)
        prefix, control_type = _text(m.group(1)), _text(m.group(2))
        line = _line_for_offset(m.start())
        snippet = m.group(0)
        symbols.append(
            Symbol(
                id=make_symbol_id(filename, control_id, "constant"),
                file=filename,
                name=control_id,
                qualified_name=f"{view_name}.{control_id}",
                kind="constant",
                language="aspx",
                signature=f'<{prefix}:{control_type} ID="{control_id}" runat="server"/>',
                parent=page_id,
                line=line,
                end_line=line,
                byte_offset=m.start(),
                byte_length=len(snippet),
                content_hash=compute_content_hash(snippet),
            )
        )

    for m in _ASPX_DIRECTIVE_RE.finditer(source_bytes):
        parse_budget.checkpoint()
        if m.group(1).lower() != b"register":
            continue
        attrs = _attrs(m.group(2))
        prefix = attrs.get("tagprefix")
        target = attrs.get("src") or attrs.get("namespace") or ""
        if not prefix:
            continue
        line = _line_for_offset(m.start())
        snippet = m.group(0)
        symbols.append(
            Symbol(
                id=make_symbol_id(filename, f"tagprefix:{prefix}", "constant"),
                file=filename,
                name=prefix,
                qualified_name=f"{prefix}:{target}",
                kind="constant",
                language="aspx",
                signature=f'<%@ Register TagPrefix="{prefix}" Src="{target}" %>',
                parent=page_id,
                line=line,
                end_line=line,
                byte_offset=m.start(),
                byte_length=len(snippet),
                content_hash=compute_content_hash(snippet),
            )
        )

    # Inline <script runat="server"> re-parsed as C#. Offsets inside the body are
    # exact only while it is valid UTF-8.
    for script_body_start, body_raw in _aspx_server_scripts(source_bytes):
        parse_budget.checkpoint()
        body = _text(body_raw)
        if not body.strip():
            continue
        offset_line = _line_for_offset(script_body_start) - 1
        wrapper_name = f"{view_name}ServerScript"
        wrapper_prefix = f"class {wrapper_name} {{\n"
        try:
            inner = parse_file(
                f"{wrapper_prefix}{body}\n}}",
                filename,
                "csharp",
            )
        except Exception:
            logger.debug("aspx inline server script parse failed", exc_info=True)
            continue
        prefix_len = len(wrapper_prefix.encode("utf-8"))
        body_start = script_body_start
        body_len = len(body_raw)
        wrapper_id = make_symbol_id(filename, wrapper_name, "class")
        rewrapped: list[tuple[Symbol, Symbol]] = []
        for sym in inner:
            parse_budget.checkpoint()
            if sym.id == wrapper_id:
                continue  # the synthetic wrapper; members are owned by the page
            qn = sym.qualified_name
            if qn.startswith(wrapper_name + "."):
                qn = qn[len(wrapper_name) + 1:]
            qn = f"{view_name}.{qn}"
            rel = max(0, sym.byte_offset - prefix_len)
            new_line = max(1, sym.line + offset_line - 1)
            rewrapped.append((sym, Symbol(
                id=make_symbol_id(filename, qn, sym.kind),
                file=filename,
                name=sym.name,
                qualified_name=qn,
                kind=sym.kind,
                language="aspx",
                signature=sym.signature,
                docstring=sym.docstring,
                summary=sym.summary,
                decorators=list(sym.decorators),
                keywords=list(sym.keywords),
                parent=page_id,
                line=new_line,
                end_line=max(new_line, sym.end_line + offset_line - 1),
                byte_offset=body_start + min(rel, body_len),
                byte_length=min(sym.byte_length, max(0, body_len - rel)),
                content_hash=sym.content_hash,
                ecosystem_context=sym.ecosystem_context,
            )))
        symbols.extend(_keep_block_parents(rewrapped))

    return symbols


# ---------------------------------------------------------------------------
# Razor (.cshtml / .razor) custom symbol extractor
# ---------------------------------------------------------------------------

# `</script\b[^>]*>`: browsers end the block at any `</script` followed by whitespace, junk
# attributes or `>` (`</script >`, `</script\t\n bar>`), and a regex ending at a bare `</script>`
# would run on to the NEXT close tag and swallow the markup between (CodeQL py/bad-tag-filter,
# code-scanning alerts 13 and 14; the first fix admitted whitespace only and CodeQL named the
# attribute form on the PR).
_RAZOR_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\b[^>]*>", re.IGNORECASE | re.DOTALL)
_RAZOR_STYLE_RE = re.compile(r"<style\b([^>]*)>(.*?)</style\b[^>]*>", re.IGNORECASE | re.DOTALL)
_RAZOR_ID_RE = re.compile(r"""\bid\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_RAZOR_SCRIPT_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_RAZOR_CODE_BLOCK_RE = re.compile(r"@(?:functions|code)\s*\{", re.IGNORECASE)
# Blazor-specific directives (@page route, @inject Type Name)
_RAZOR_PAGE_RE = re.compile(r'^@page\s+"([^"]+)"', re.MULTILINE)
_RAZOR_INJECT_RE = re.compile(r'^@inject\s+(\S+)\s+(\w+)', re.MULTILINE)

# Astro (.astro) — mixed-language components: TypeScript frontmatter + HTML template
# + optional <script> (client JS) and <style> blocks.
# Grammar reference: https://github.com/virchau13/tree-sitter-astro
_ASTRO_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\b[^>]*>", re.IGNORECASE | re.DOTALL)  # see the Razor twin
_ASTRO_STYLE_RE = re.compile(r"<style\b([^>]*)>(.*?)</style\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ASTRO_SCRIPT_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_ASTRO_SCRIPT_LANG_RE = re.compile(r"""\blang\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_ASTRO_SCRIPT_TYPE_RE = re.compile(r"""\btype\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_ASTRO_ID_RE = re.compile(r"""\bid\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)


def _astro_script_language(attrs: str) -> str:
    """Infer parse language for an Astro <script> block."""
    m = _ASTRO_SCRIPT_LANG_RE.search(attrs or "")
    if not m:
        return "javascript"
    lang = m.group(1).strip().lower()
    if lang in {"ts", "typescript"}:
        return "typescript"
    if lang == "tsx":
        return "tsx"
    if lang == "jsx":
        return "jsx"
    return "javascript"


def _astro_script_is_json(attrs: str) -> bool:
    """Return True when script type is JSON/JSON-LD and should be skipped."""
    m = _ASTRO_SCRIPT_TYPE_RE.search(attrs or "")
    if not m:
        return False
    return "json" in m.group(1).strip().lower()


def _keep_block_parents(pairs: list[tuple[Symbol, Symbol]]) -> list[Symbol]:
    """The rewrapped symbols of one embedded block, each owned by what its OWN
    parse said owns it (L-37).

    `pairs` is `(parsed, rewrapped)`, the rewrapped one carrying the
    container (component, view) as its parent. A symbol whose parsed parent
    is in the same block takes that parent's rewrapped id instead; one whose
    parsed parent is absent or unpublished (Razor's shim class) keeps the
    container. ⚠⚠ Astro and Razor each rewrapped with ONE fixed parent, so a
    class's members were owned by the component or view -- the ownership
    #861 fixed for Vue and Svelte, found again one parser over. Both call
    this, so the next embedded-block parser has one rule to reach for.
    """
    new_ids = {old.id: new.id for old, new in pairs}
    for old, new in pairs:
        parse_budget.checkpoint()
        if old.parent in new_ids:
            new.parent = new_ids[old.parent]
    return [new for _, new in pairs]


def _parse_razor_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Razor (.cshtml / .razor) templates.

    Strategy:
    - Synthetic view/component symbol from filename
    - HTML ids as constant symbols
    - <script src="..."> as function symbols
    - Inline <script> blocks re-parsed as JavaScript
    - @functions/@code blocks re-parsed as C# inside a synthetic shim class
    - <style> blocks emitted as constant symbols for retrievable structure
    - @page routes emitted as constant symbols (Blazor components)
    - @inject directives emitted as constant symbols (Blazor components)
    """
    from pathlib import Path as _Path

    content = source_bytes.decode("utf-8", errors="replace")
    view_name = _Path(filename).stem
    total_lines = content.count("\n") + 1
    symbols: list[Symbol] = []

    view_symbol = Symbol(
        id=make_symbol_id(filename, view_name, "class"),
        file=filename,
        name=view_name,
        qualified_name=view_name,
        kind="class",
        language="razor",
        signature=f"view {view_name}",
        line=1,
        end_line=total_lines,
        byte_offset=0,
        byte_length=len(source_bytes),
        content_hash=compute_content_hash(source_bytes),
    )
    symbols.append(view_symbol)

    _line_for_offset = _line_numbers(content)

    def _rewrap_symbol(
        sym: Symbol,
        block_offset: int,
        line_offset_zero_based: int,
        block_length: int,
        parent: Optional[Symbol],
        qualified_prefix: Optional[str] = None,
    ) -> Symbol:
        qualified_name = sym.qualified_name
        if qualified_prefix:
            if qualified_name.startswith("__RazorShim__."):
                qualified_name = qualified_name[len("__RazorShim__."):]
            qualified_name = f"{qualified_prefix}.{qualified_name}"
        elif qualified_name.startswith("__RazorShim__."):
            qualified_name = qualified_name[len("__RazorShim__."):]

        return Symbol(
            id=make_symbol_id(filename, qualified_name, sym.kind),
            file=filename,
            name=sym.name,
            qualified_name=qualified_name,
            kind=sym.kind,
            language=sym.language,
            signature=sym.signature,
            docstring=sym.docstring,
            summary=sym.summary,
            decorators=list(sym.decorators),
            keywords=list(sym.keywords),
            parent=parent.id if parent else None,
            line=sym.line + line_offset_zero_based,
            end_line=sym.end_line + line_offset_zero_based,
            byte_offset=max(block_offset, block_offset + max(0, sym.byte_offset)),
            byte_length=min(sym.byte_length, block_length),
            content_hash=sym.content_hash,
            ecosystem_context=sym.ecosystem_context,
        )

    # HTML ids and external script refs
    seen_ids: set[str] = set()
    for match in _RAZOR_ID_RE.finditer(content):
        parse_budget.checkpoint()
        elem_id = match.group(1)
        if elem_id in seen_ids:
            continue
        seen_ids.add(elem_id)
        line_no = _line_for_offset(match.start())
        snippet = match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{view_name}.{elem_id}", "constant"),
            file=filename,
            name=elem_id,
            qualified_name=f"{view_name}.{elem_id}",
            kind="constant",
            language="razor",
            signature=match.group(0),
            parent=view_symbol.id,
            line=line_no,
            end_line=line_no,
            byte_offset=match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    seen_script_src: set[str] = set()
    script_index = 0
    for script_match in _RAZOR_SCRIPT_RE.finditer(content):
        parse_budget.checkpoint()
        script_index += 1
        attrs = script_match.group(1) or ""
        body = script_match.group(2) or ""
        line_no = _line_for_offset(script_match.start())

        src_match = _RAZOR_SCRIPT_SRC_RE.search(attrs)
        if src_match:
            src = src_match.group(1)
            if src not in seen_script_src:
                seen_script_src.add(src)
                name = src.rsplit("/", 1)[-1] if "/" in src else src
                snippet = src_match.group(0).encode("utf-8")
                symbols.append(Symbol(
                    id=make_symbol_id(filename, f"{view_name}.{src}", "function"),
                    file=filename,
                    name=name,
                    qualified_name=f"{view_name}.{src}",
                    kind="function",
                    language="razor",
                    signature=f'<script src="{src}">',
                    parent=view_symbol.id,
                    line=line_no,
                    end_line=line_no,
                    byte_offset=script_match.start() + src_match.start(),
                    byte_length=len(snippet),
                    content_hash=compute_content_hash(snippet),
                ))

        if body.strip():
            body_start = script_match.start(2)
            body_line_offset = _line_for_offset(body_start) - 1
            js_symbols = parse_file(body, f"{filename}#script{script_index}.js", "javascript")
            symbols.extend(_keep_block_parents([
                (
                    js_sym,
                    _rewrap_symbol(
                        js_sym,
                        block_offset=body_start,
                        line_offset_zero_based=body_line_offset,
                        block_length=len(body.encode("utf-8")),
                        parent=view_symbol,
                        qualified_prefix=view_name,
                    ),
                )
                for js_sym in js_symbols
            ]))

    for idx, style_match in enumerate(_RAZOR_STYLE_RE.finditer(content), start=1):
        parse_budget.checkpoint()
        attrs = (style_match.group(1) or "").strip()
        line_no = _line_for_offset(style_match.start())
        style_name = f"style_{idx}"
        tag_sig = "<style>"
        if attrs:
            tag_sig = f"<style{attrs}>"
        snippet = style_match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{view_name}.{style_name}", "constant"),
            file=filename,
            name=style_name,
            qualified_name=f"{view_name}.{style_name}",
            kind="constant",
            language="razor",
            signature=tag_sig,
            parent=view_symbol.id,
            line=line_no,
            end_line=_line_for_offset(style_match.end()),
            byte_offset=style_match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    brace_blocks = _RazorBraceBlocks(content)
    for code_match in _RAZOR_CODE_BLOCK_RE.finditer(content):
        parse_budget.checkpoint()
        block = brace_blocks.block(code_match.end() - 1)
        if block is None:
            continue
        body_start, body_end = block
        body = content[body_start:body_end]
        if not body.strip():
            continue

        wrapper_prefix = "class __RazorShim__ {\n"
        wrapper_suffix = "\n}"
        wrapped = f"{wrapper_prefix}{body}{wrapper_suffix}"
        csharp_symbols = parse_file(wrapped, f"{filename}#razor.cs", "csharp")
        body_line_offset = _line_for_offset(body_start) - 2
        body_offset = body_start - len(wrapper_prefix.encode("utf-8"))
        body_length = len(body.encode("utf-8"))

        # The shim is skipped, so its direct members (a `@code` method or
        # field) find no parent in the block and keep the view.
        symbols.extend(_keep_block_parents([
            (
                csharp_sym,
                _rewrap_symbol(
                    csharp_sym,
                    block_offset=body_offset,
                    line_offset_zero_based=body_line_offset,
                    block_length=body_length,
                    parent=view_symbol,
                    qualified_prefix=view_name,
                ),
            )
            for csharp_sym in csharp_symbols
            if csharp_sym.name != "__RazorShim__"
        ]))

    # Extract @page routes (Blazor components)
    for page_match in _RAZOR_PAGE_RE.finditer(content):
        parse_budget.checkpoint()
        route = page_match.group(1)
        line_no = _line_for_offset(page_match.start())
        snippet = page_match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{view_name}.@page:{route}", "constant"),
            file=filename,
            name=route,
            qualified_name=f"{view_name}.@page:{route}",
            kind="constant",
            language="razor",
            signature=f'@page "{route}"',
            parent=view_symbol.id,
            line=line_no,
            end_line=line_no,
            byte_offset=page_match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    # Extract @inject directives (Blazor components)
    for inject_match in _RAZOR_INJECT_RE.finditer(content):
        parse_budget.checkpoint()
        service_type = inject_match.group(1)
        prop_name = inject_match.group(2)
        line_no = _line_for_offset(inject_match.start())
        snippet = inject_match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{view_name}.{prop_name}", "constant"),
            file=filename,
            name=prop_name,
            qualified_name=f"{view_name}.{prop_name}",
            kind="constant",
            language="razor",
            signature=f"@inject {service_type} {prop_name}",
            parent=view_symbol.id,
            line=line_no,
            end_line=line_no,
            byte_offset=inject_match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    symbols.sort(key=lambda s: (s.line, s.byte_offset, s.name))
    return symbols


# ---------------------------------------------------------------------------
# Ruby ERB templates (.erb)
# ---------------------------------------------------------------------------
#
# Every pass parses a same-length copy of the file, so a symbol's line and
# byte offset are the original file's with no arithmetic: the Ruby in the tags
# (everything else blanked), the host text (tags filled), and an HTML host's
# <script> bodies. Bytes throughout, never decoded text: a non-ASCII character
# before a symbol would otherwise move its slice (the aspx fixtures' lesson).


def _erb_fill_table(fill: int) -> bytes:
    """A bytes.translate table sending every byte but a line break to ``fill``."""
    table = bytearray([fill]) * 256
    table[0x0A] = 0x0A
    table[0x0D] = 0x0D
    return bytes(table)


_ERB_BLANK = _erb_fill_table(0x20)
# Each line of an output tag in host text becomes a token of its own length:
# `X`, a code of four characters no other token shares, then X's
# (`<%= name %>` -> `X0000XXXXXX`; a line too short for one is blanked).
# That is a name in JavaScript, YAML and Java, and a constant in Ruby, so
# `class <%= name %>Report` stays a class. No two tags fill alike, so a filled
# name maps back to its tags by lookup, wherever the parser put it, and two
# tag-built YAML keys stay two keys.
_ERB_HOLE = _erb_fill_table(ord("X"))
_ERB_TOKEN_DIGITS = b"0123456789abcdefghijklmnopqrstuvwxyz"
_ERB_TOKEN_CODE = re.compile(r"X([0-9a-z]{4})")
_ERB_TOKEN_CODE_IN_FILE = re.compile(rb"X([0-9a-z]{4})")
# What a token covers: a line of an output tag, its indentation and trailing
# blanks left out. A piece shorter than `<%=%>` has no room for a code and is
# blanked with the indentation, so no name is a bare run of X's.
_ERB_TOKEN_PIECE = re.compile(rb"[^\s](?:[^\r\n]*[^\s])?")
_ERB_ID_RE = re.compile(rb"""(?<![\w:-])id\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_ERB_SLOT_RE = re.compile(rb"\b(content_for|provide|yield)(?:[ \t]+|[ \t]*\([ \t]*):([A-Za-z_]\w*)")


def _erb_tags(source: bytes) -> list[tuple[int, int, int, int, str]]:
    """``(start, code_start, code_end, end, kind)`` for each tag, in order.

    ``kind`` is ``"output"`` (``<%=``, ``<%==``), ``"code"`` (``<%``, ``<%-``)
    or ``"comment"`` (``<%#``); ``-%>`` closes like ``%>``. ``<%%`` is template
    text. A tag that never closes runs to the end of the file.
    """
    tags: list[tuple[int, int, int, int, str]] = []
    size = len(source)
    pos = 0
    while True:
        parse_budget.checkpoint()
        start = source.find(b"<%", pos)
        if start < 0:
            break
        code_start = start + 2
        marker = source[code_start:code_start + 1]
        if marker == b"%":
            pos = code_start + 1
            continue
        if marker == b"#":
            kind = "comment"
        elif marker == b"=":
            kind = "output"
            code_start += 2 if source[code_start + 1:code_start + 2] == b"=" else 1
        else:
            kind = "code"
            if marker == b"-":
                code_start += 1
        close = source.find(b"%>", code_start)
        if close < 0:
            tags.append((start, code_start, size, size, kind))
            break
        code_end = close - 1 if close > code_start and source[close - 1] == 0x2D else close
        tags.append((start, code_start, code_end, close + 2, kind))
        pos = close + 2
    return tags


def _erb_masks(source: bytes, tags: Optional[list] = None) -> tuple[bytes, bytes]:
    """``(ruby, host)``: two copies of an ERB file, each its length, each with
    its line breaks where they were.

    ``ruby`` keeps only the code inside ``<% %>`` and ``<%= %>`` tags and ends
    each tag with ``;``, so adjacent tags and a block opened in one tag and
    closed in another stay valid Ruby. ``host`` keeps the template text, fills
    each line of an output tag with its own token (``_ERB_HOLE``'s comment),
    and blanks statement and comment tags and the rest of an output tag
    (``_ERB_TOKEN_PIECE``). A code that follows an ``X`` anywhere in the file,
    with its output tags filled by X's, is never handed out, so no literal
    text, alone or after a tag, reads as a token.
    ⚠ A Ruby ``#`` comment inside a tag runs to the line's end in the copy, so
    a later tag on the SAME line is commented out with it.
    """
    if tags is None:
        tags = _erb_tags(source)
    filled = bytearray(source)
    for start, _, _, end, kind in tags:
        parse_budget.checkpoint()
        if kind == "output":
            filled[start:end] = source[start:end].translate(_ERB_HOLE)
    taken = {m.group(1) for m in _ERB_TOKEN_CODE_IN_FILE.finditer(filled)}
    ordinal = 0
    ruby = bytearray(source.translate(_ERB_BLANK))
    host = bytearray(source)
    for start, code_start, code_end, end, kind in tags:
        parse_budget.checkpoint()
        host[start:end] = source[start:end].translate(_ERB_BLANK)
        if kind == "output":
            for piece in _ERB_TOKEN_PIECE.finditer(source, start, end):
                parse_budget.checkpoint()
                if piece.end() - piece.start() < 5:
                    continue
                host[piece.start():piece.end()] = piece.group().translate(_ERB_HOLE)
                code = b""
                while ordinal < 36 ** 4:
                    parse_budget.checkpoint()
                    code = bytes(_ERB_TOKEN_DIGITS[ordinal // 36 ** i % 36] for i in (3, 2, 1, 0))
                    ordinal += 1
                    if code not in taken:
                        break
                    code = b""
                if code:
                    host[piece.start() + 1:piece.start() + 5] = code
        if kind == "comment":
            continue
        ruby[code_start:code_end] = source[code_start:code_end]
        if code_end < end:
            ruby[code_end] = 0x3B  # `;`
    return bytes(ruby), bytes(host)


def _erb_tokens(source: bytes, host: bytes, tags: list) -> dict[str, tuple[str, str]]:
    """``code -> (token, tag text)`` for each token ``_erb_masks`` wrote."""
    tokens: dict[str, tuple[str, str]] = {}
    for start, _, _, end, kind in tags:
        parse_budget.checkpoint()
        if kind != "output":
            continue
        for piece in _ERB_TOKEN_PIECE.finditer(source, start, end):
            parse_budget.checkpoint()
            token = host[piece.start():piece.end()].decode("ascii", errors="replace")
            match = _ERB_TOKEN_CODE.match(token)
            if match:
                text = source[piece.start():piece.end()].decode("utf-8", errors="replace")
                tokens[match.group(1)] = (token, text)
    return tokens


def _erb_host_language(filename: str) -> Optional[str]:
    """The language of an ERB file's template text, from the suffix before
    ``.erb`` with any ``+variant`` dropped (``show.js.erb`` -> javascript).

    None for HTML, a bare ``.erb``, and a format no parser reads (``.text``,
    ``.turbo_stream``, ``.iphone``): those get the HTML pass.
    """
    from .languages import LANGUAGE_EXTENSIONS

    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if base.lower().endswith(".erb"):
        base = base[:-4]
    if "." not in base:
        return None
    inner = base.rsplit(".", 1)[-1].split("+", 1)[0].lower()
    language = LANGUAGE_EXTENSIONS.get("." + inner)
    if language in (None, "html", "erb"):
        return None
    return language


def _erb_script_bodies(host: bytes) -> list[tuple[int, int]]:
    """``(start, end)`` of each closed ``<script>`` body, found in one forward
    pass (a lazy regex rescans to the end for every unclosed tag)."""
    low = host.lower()
    bodies: list[tuple[int, int]] = []
    pos = 0
    while True:
        parse_budget.checkpoint()
        open_at = low.find(b"<script", pos)
        if open_at < 0:
            break
        after = open_at + len(b"<script")
        if after < len(low) and low[after] not in b" \t\r\n/>":
            pos = after
            continue
        gt = low.find(b">", after)
        if gt < 0:
            break
        close = low.find(b"</script", gt + 1)
        if close < 0:
            break
        bodies.append((gt + 1, close))
        pos = close + len(b"</script")
    return bodies


def _erb_adopt(
    parsed: list[Symbol],
    filename: str,
    view: Symbol,
    source: bytes,
    tokens: dict[str, tuple[str, str]],
) -> list[Symbol]:
    """Re-home one pass's symbols in the ERB file: its path, the view as owner
    (unless their own parse gave them one), a hash of the ORIGINAL bytes.

    A name the host copy filled from an output tag (``X0000XXXXXXReport``) is
    named by the tag's own text instead (``<%= class_name %>Report``), in the
    symbol, its qualified name, id, signature, docstring, decorators and call
    references. Each line of an output tag fills to a token no other shares
    (``_ERB_HOLE``'s comment), so the restore is a lookup and reads the same
    wherever a parser copied, quoted or re-parented the name.
    """

    def _restore(text: str) -> str:
        # A code whose full token is not written here (a name cut short) is
        # left as written, never read past.
        if not tokens or "X" not in text:
            return text
        pieces: list[str] = []
        kept = scan = 0
        while True:
            parse_budget.checkpoint()
            match = _ERB_TOKEN_CODE.search(text, scan)
            if match is None:
                break
            entry = tokens.get(match.group(1))
            if entry is None or not text.startswith(entry[0], match.start()):
                scan = match.start() + 1
                continue
            pieces.append(text[kept:match.start()])
            pieces.append(entry[1])
            kept = scan = match.start() + len(entry[0])
        pieces.append(text[kept:])
        return "".join(pieces)

    pairs: list[tuple[Symbol, Symbol]] = []
    for sym in parsed:
        parse_budget.checkpoint()
        qualified = f"{view.name}.{_restore(sym.qualified_name)}"
        piece = source[sym.byte_offset:sym.byte_offset + sym.byte_length]
        pairs.append((sym, replace(
            sym,
            id=make_symbol_id(filename, qualified, sym.kind),
            file=filename,
            name=_restore(sym.name),
            qualified_name=qualified,
            signature=_restore(sym.signature),
            docstring=_restore(sym.docstring),
            decorators=[_restore(d) for d in sym.decorators],
            call_references=[_restore(c) for c in sym.call_references],
            parent=view.id,
            content_hash=compute_content_hash(piece),
        )))
    return _keep_block_parents(pairs)


def _parse_erb_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from a Ruby ERB template (``.erb``).

    - A view symbol named for the file up to its first dot (``_form.html.erb``
      -> ``_form``), spanning the file.
    - The Ruby inside tags, parsed as Ruby (a ``def`` in a view, rare).
    - A host the inner suffix names a parser for (``.js.erb``, ``.rb.erb``,
      ``.yml.erb``, ...): its text parsed in that language, each symbol keeping
      that language.
    - An HTML host, a bare ``.erb`` or a format with no parser: static HTML ids
      and inline ``<script>`` bodies parsed as JavaScript.
    - ``content_for``/``provide``/``yield :name`` slots, for any host.
    """
    source = source_bytes
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    view_name = base.split(".", 1)[0] or base
    newlines = [m.start() for m in re.finditer(b"\n", source)]

    def line_of(offset: int) -> int:
        return bisect.bisect_left(newlines, offset) + 1

    view = Symbol(
        id=make_symbol_id(filename, view_name, "class"),
        file=filename,
        name=view_name,
        qualified_name=view_name,
        kind="class",
        language="erb",
        signature=f"view {view_name}",
        line=1,
        end_line=len(newlines) + 1,
        byte_offset=0,
        byte_length=len(source),
        content_hash=compute_content_hash(source),
    )
    symbols: list[Symbol] = [view]

    tags = _erb_tags(source)
    ruby, host = _erb_masks(source, tags)
    tokens = _erb_tokens(source, host, tags)

    def _nested(masked: bytes, suffix: str, language: str, with_tokens: bool) -> None:
        if not masked.strip():
            return
        parsed = parse_file(
            masked.decode("utf-8", errors="replace"), f"{filename}#{suffix}", language, source_bytes=masked
        )
        symbols.extend(_erb_adopt(parsed, filename, view, source, tokens if with_tokens else {}))

    if any(kind != "comment" for *_, kind in tags):
        _nested(ruby, "erb.rb", "ruby", with_tokens=False)

    host_language = _erb_host_language(filename)
    if host_language is not None:
        _nested(host, f"host.{host_language}", host_language, with_tokens=True)
    else:
        bodies = _erb_script_bodies(host)
        if bodies:
            scripts = bytearray(host.translate(_ERB_BLANK))
            for start, end in bodies:
                parse_budget.checkpoint()
                scripts[start:end] = host[start:end]
            _nested(bytes(scripts), "script.js", "javascript", with_tokens=True)

        tag_starts = [t[0] for t in tags]
        seen_ids: set[str] = set()
        for match in _ERB_ID_RE.finditer(source):
            parse_budget.checkpoint()
            i = bisect.bisect_right(tag_starts, match.start()) - 1
            if i >= 0 and tags[i][3] > match.start():
                continue  # inside a tag: Ruby, not markup
            elem_id = match.group(1).decode("utf-8", errors="replace")
            if elem_id in seen_ids:
                continue
            seen_ids.add(elem_id)
            snippet = match.group(0)
            symbols.append(Symbol(
                id=make_symbol_id(filename, f"{view_name}.{elem_id}", "constant"),
                file=filename,
                name=elem_id,
                qualified_name=f"{view_name}.{elem_id}",
                kind="constant",
                language="erb",
                signature=snippet.decode("utf-8", errors="replace"),
                parent=view.id,
                line=line_of(match.start()),
                end_line=line_of(match.end()),
                byte_offset=match.start(),
                byte_length=len(snippet),
                content_hash=compute_content_hash(snippet),
            ))

    seen_slots: set[tuple[bytes, bytes]] = set()
    for match in _ERB_SLOT_RE.finditer(ruby):
        parse_budget.checkpoint()
        verb, slot = match.group(1), match.group(2)
        if (verb, slot) in seen_slots:
            continue
        seen_slots.add((verb, slot))
        name = slot.decode("ascii")
        label = f"{verb.decode('ascii')}:{name}"
        snippet = source[match.start():match.end()]
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{view_name}.{label}", "constant"),
            file=filename,
            name=name,
            qualified_name=f"{view_name}.{label}",
            kind="constant",
            language="erb",
            signature=f"{verb.decode('ascii')} :{name}",
            parent=view.id,
            line=line_of(match.start()),
            end_line=line_of(match.end()),
            byte_offset=match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    # The view leads, always: the indexer reads a file's language off its first
    # symbol, and host code can start at byte 0 or (YAML merge keys) at line 0.
    # Two symbols sharing an id (a `def` in each branch of an `if`) are both
    # kept; parse_file numbers them `~1`/`~2` after this returns.
    symbols.sort(key=lambda s: (s is not view, s.line, s.byte_offset, s.name))
    return symbols


def _parse_template_symbols(
    source_bytes: bytes,
    filename: str,
    engine_language: str,
    repo: Optional[str] = None,
) -> list[Symbol]:
    """Extract symbols from a templating-engine file over a supported language.

    A template file (e.g. ``foo.ts.j2``) wraps an underlying source language
    with engine constructs. We (1) optionally extract the engine's own named
    definitions (Jinja/Twig ``{% macro %}`` / ``{% block %}``), (2) mask the
    engine constructs while preserving byte offsets and line numbers, then
    (3) re-parse the masked text as the underlying language. Because the mask is
    offset-preserving, the underlying symbols already carry correct positions in
    the template file — no block-offset rewrapping is needed. Mirrors
    _parse_sql_symbols' ``dbt_directives + sql_body`` composition.

    The underlying language is re-derived from the filename's middle extension
    (``foo.ts.j2`` → ``typescript``), so any supported language works as the
    template body. Returns the engine's directive symbols even when the
    underlying language is absent or unsupported (bare/unparseable body).

    ``repo`` is forwarded into the recursive body parse so the underlying
    language honors per-project ``.jcodemunch.jsonc`` enable/disable gating.
    """
    text = source_bytes.decode("utf-8", errors="replace")

    engine = TEMPLATE_ENGINES.get(engine_language)
    directive_symbols: list[Symbol] = []
    if engine is not None and engine.directive_extractor is not None:
        try:
            directive_symbols = engine.directive_extractor(
                text, filename, engine_language
            )
        except Exception:
            directive_symbols = []

    underlying = template_underlying_language(filename)
    if not underlying:
        return directive_symbols

    masked = mask_template_keep_offsets(text, engine_language)
    # Recurse into the underlying language. `underlying` is never a template
    # engine (its extension carries no engine suffix), so this cannot loop.
    underlying_symbols = parse_file(
        masked, filename, underlying, source_bytes=masked.encode("utf-8"), repo=repo
    )
    return directive_symbols + underlying_symbols


def _parse_astro_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Astro (.astro) components.

    Strategy (mirrors virchau13/tree-sitter-astro grammar node types):
    - Synthetic component symbol from filename  (→ "frontmatter" node)
    - Frontmatter block (--- ... ---) re-parsed as TypeScript  (→ TypeScript AST)
    - Inline <script> blocks re-parsed as JavaScript  (→ "script_element" node)
    - <script src="..."> emitted as function symbols
    - <style> blocks emitted as constant symbols  (→ "style_element" node)

    Forward-compat: if tree-sitter-language-pack adds the Astro grammar in a
    future release, ASTRO_SPEC.ts_language="astro" will activate the generic
    spec-walk path automatically without changing any caller.
    """
    from pathlib import Path as _Path

    raw_content = source_bytes.decode("utf-8", errors="replace")
    frontmatter, template_body, fm_start_line, template_start_line = split_astro_frontmatter(raw_content)
    content = raw_content[1:] if raw_content.startswith("\ufeff") else raw_content
    component_name = _Path(filename).stem
    total_lines = content.count("\n") + 1
    symbols: list[Symbol] = []

    component_symbol = Symbol(
        id=make_symbol_id(filename, component_name, "class"),
        file=filename,
        name=component_name,
        qualified_name=component_name,
        kind="class",
        language="astro",
        signature=f"component {component_name}",
        line=1,
        end_line=total_lines,
        byte_offset=0,
        byte_length=len(source_bytes),
        content_hash=compute_content_hash(source_bytes),
    )
    symbols.append(component_symbol)

    line_starts = [0]
    for idx, ch in enumerate(content):
        parse_budget.checkpoint()
        if ch == "\n":
            line_starts.append(idx + 1)

    def _line_start_offset(line_no: int) -> int:
        if line_no <= 1:
            return 0
        if line_no - 1 < len(line_starts):
            return line_starts[line_no - 1]
        return len(content)

    _line_for_offset = _line_numbers(content)

    def _rewrap_symbol(
        sym: Symbol,
        block_offset: int,
        line_offset_zero_based: int,
        block_length: int,
        parent: Optional[Symbol],
        qualified_prefix: Optional[str] = None,
    ) -> Symbol:
        qualified_name = sym.qualified_name
        if qualified_prefix:
            qualified_name = f"{qualified_prefix}.{qualified_name}"
        return Symbol(
            id=make_symbol_id(filename, qualified_name, sym.kind),
            file=filename,
            name=sym.name,
            qualified_name=qualified_name,
            kind=sym.kind,
            language=sym.language,
            signature=sym.signature,
            docstring=sym.docstring,
            summary=sym.summary,
            decorators=list(sym.decorators),
            keywords=list(sym.keywords),
            parent=parent.id if parent else None,
            line=sym.line + line_offset_zero_based,
            end_line=sym.end_line + line_offset_zero_based,
            byte_offset=max(block_offset, block_offset + max(0, sym.byte_offset)),
            byte_length=min(sym.byte_length, block_length),
            content_hash=sym.content_hash,
            ecosystem_context=sym.ecosystem_context,
        )

    def _rewrap_block(
        block_symbols: list[Symbol],
        block_offset: int,
        line_offset_zero_based: int,
        block_length: int,
        qualified_prefix: str,
    ) -> None:
        # L-37: members keep their own class as parent (`_keep_block_parents`).
        symbols.extend(_keep_block_parents([
            (sym, _rewrap_symbol(
                sym,
                block_offset=block_offset,
                line_offset_zero_based=line_offset_zero_based,
                block_length=block_length,
                parent=component_symbol,
                qualified_prefix=qualified_prefix,
            ))
            for sym in block_symbols
        ]))

    # ── 1. Frontmatter block (--- ... ---)
    if frontmatter is not None:
        fm_start_offset = _line_start_offset(fm_start_line)
        fm_line_off = fm_start_line - 1
        fm_bytes = frontmatter.encode("utf-8")
        ts_symbols = parse_file(frontmatter, f"{filename}#frontmatter.ts", "typescript")
        _rewrap_block(
            ts_symbols,
            block_offset=fm_start_offset,
            line_offset_zero_based=fm_line_off,
            block_length=len(fm_bytes),
            qualified_prefix=component_name,
        )

    # ── 2. Template IDs (comments stripped, offsets preserved)
    template_offset = _line_start_offset(template_start_line)
    masked_template = mask_html_comments_keep_offsets(template_body)
    seen_ids: set[str] = set()
    for id_match in _ASTRO_ID_RE.finditer(masked_template):
        parse_budget.checkpoint()
        elem_id = id_match.group(1)
        if elem_id in seen_ids:
            continue
        seen_ids.add(elem_id)
        absolute_offset = template_offset + id_match.start()
        line_no = _line_for_offset(absolute_offset)
        snippet = id_match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{component_name}.{elem_id}", "constant"),
            file=filename,
            name=elem_id,
            qualified_name=f"{component_name}.{elem_id}",
            kind="constant",
            language="astro",
            signature=id_match.group(0),
            parent=component_symbol.id,
            line=line_no,
            end_line=line_no,
            byte_offset=absolute_offset,
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
        ))

    # ── 3. <script> blocks (client-side JS/TS)
    for script_idx, script_match in enumerate(_ASTRO_SCRIPT_RE.finditer(content), start=1):
        parse_budget.checkpoint()
        attrs = script_match.group(1)
        body = script_match.group(2)

        # External <script src="..."> → lightweight function symbol
        src_m = _ASTRO_SCRIPT_SRC_RE.search(attrs)
        if src_m:
            src_name = src_m.group(1)
            snippet = script_match.group(0).encode("utf-8")
            symbols.append(Symbol(
                id=make_symbol_id(filename, f"script:{src_name}", "function"),
                file=filename,
                name=src_name,
                qualified_name=f"{component_name}.script:{src_name}",
                kind="function",
                language="astro",
                signature=f'<script src="{src_name}">',
                line=_line_for_offset(script_match.start()),
                end_line=_line_for_offset(script_match.end()),
                byte_offset=script_match.start(),
                byte_length=len(snippet),
                content_hash=compute_content_hash(snippet),
                parent=component_symbol.id,
            ))
            continue

        # JSON/JSON-LD payloads are data, not executable code symbols.
        if _astro_script_is_json(attrs):
            continue

        # Inline <script> → re-parse in inferred JS/TS language.
        body_start = script_match.start(2)
        body_bytes = body.encode("utf-8")
        line_off = _line_for_offset(body_start) - 1
        script_language = _astro_script_language(attrs)
        script_symbols = parse_file(body, f"{filename}#script{script_idx}.{script_language}", script_language)
        _rewrap_block(
            script_symbols,
            block_offset=body_start,
            line_offset_zero_based=line_off,
            block_length=len(body_bytes),
            qualified_prefix=f"{component_name}.script{script_idx}",
        )

    # ── 4. <style> blocks → constant symbol (like Razor)
    for style_match in _ASTRO_STYLE_RE.finditer(content):
        parse_budget.checkpoint()
        line_no = _line_for_offset(style_match.start())
        style_name = f"style:{line_no}"
        snippet = style_match.group(0).encode("utf-8")
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{component_name}.{style_name}", "constant"),
            file=filename,
            name=style_name,
            qualified_name=f"{component_name}.{style_name}",
            kind="constant",
            language="astro",
            signature=f"<style> at line {line_no}",
            line=line_no,
            end_line=_line_for_offset(style_match.end()),
            byte_offset=style_match.start(),
            byte_length=len(snippet),
            content_hash=compute_content_hash(snippet),
            parent=component_symbol.id,
        ))

    # Dedup while preserving insertion order for stable sort.
    deduped: list[Symbol] = []
    seen_symbol_keys: set[tuple[str, int, int, int]] = set()
    for sym in symbols:
        parse_budget.checkpoint()
        dedup_key = (sym.id, sym.line, sym.end_line, sym.byte_offset)
        if dedup_key in seen_symbol_keys:
            continue
        seen_symbol_keys.add(dedup_key)
        deduped.append(sym)

    deduped.sort(key=lambda s: (s.line, s.byte_offset, s.name))
    return deduped


_RAZOR_CODE_STOP_RE = re.compile(r"""[/@'"{}]""")
_RAZOR_CODE, _RAZOR_LINE_COMMENT, _RAZOR_BLOCK_COMMENT, _RAZOR_SINGLE, _RAZOR_DOUBLE, _RAZOR_VERBATIM = range(6)
_RAZOR_STRING_STOP_RE = {_RAZOR_SINGLE: re.compile(r"[\\']"), _RAZOR_DOUBLE: re.compile(r'[\\"]')}


class _RazorBraceBlocks:
    """The body of each Razor ``@code {`` / ``@functions {`` block in one file.

    ``block(brace_pos)`` returns the ``[start, end)`` slice inside the braces,
    or None when the block never closes. A brace inside a string, a verbatim
    string or a comment does not count, and each block is read as C# starting
    in code AT its own brace, whatever an earlier block was in the middle of.

    ⚠ The answers for every block of a file share one set of scans (L-117).
    The function this replaces scanned from each brace to its closing brace,
    or to the end of the file when there was none, so N unclosed blocks cost
    N scans of the rest of the file. Here a scan stops at the first place an
    earlier scan already reached IN THE SAME STATE (code, a comment, a string):
    from there the two read the same characters the same way.

    ⚠ A brace's closing brace is read from the brace after it, never walked
    to: `_closer_from` holds, per brace, the closing brace an opening brace
    just before it would get. Stepping over the matched pairs that follow
    was the pairs again for every unclosed block in front of them.

    ⚠ Two scans that have not met yet can still look for the same thing: N
    blocks that each open a comment nothing closes each search to the end of
    the file for its end. So the last search per state is kept, and a search
    that starts inside its span takes its answer (`_next_stop`).
    """

    def __init__(self, content: str) -> None:
        self._content = content
        # (stop position * 6 + state) -> the first brace at or after that stop
        # on its scan, as an index into the lists below; -1 when there is none
        self._first_brace: dict[int, int] = {}
        self._pos: list[int] = []
        self._opens: list[bool] = []
        self._next: list[int] = []   # the brace after this one on its scan
        self._match: list[int] = []  # for an opening brace, the brace that closes it
        # the first brace at or after this one, on its scan, that is not part
        # of a matched pair: a closing brace, or -1 when there is none
        self._closer_from: list[int] = []
        # per state: (where the last search started, the stop it found or -1)
        self._searched: list[tuple[int, int]] = [(len(content) + 1, -1)] * 6

    def _next_stop(self, state: int, i: int) -> int:
        """The first character at or after ``i`` that ``state`` has to read."""
        searched_from, stop = self._searched[state]
        if searched_from <= i and (stop < 0 or stop >= i):
            return stop
        content = self._content
        if state == _RAZOR_CODE:
            found = _RAZOR_CODE_STOP_RE.search(content, i)
            stop = found.start() if found else -1
        elif state == _RAZOR_LINE_COMMENT:
            stop = content.find("\n", i)
        elif state == _RAZOR_BLOCK_COMMENT:
            stop = content.find("*/", i)
        elif state == _RAZOR_VERBATIM:
            stop = content.find('"', i)
        else:
            found = _RAZOR_STRING_STOP_RE[state].search(content, i)
            stop = found.start() if found else -1
        self._searched[state] = (i, stop)
        return stop

    def block(self, brace_pos: int) -> Optional[tuple[int, int]]:
        content = self._content
        if brace_pos < 0 or brace_pos >= len(content) or content[brace_pos] != "{":
            return None
        key = brace_pos * 6 + _RAZOR_CODE
        if key not in self._first_brace:
            self._scan(brace_pos)
        closer = self._match[self._first_brace[key]]
        if closer < 0:
            return None
        return brace_pos + 1, self._pos[closer]

    def _scan(self, start: int) -> None:
        content = self._content
        first_brace = self._first_brace
        state = _RAZOR_CODE
        i = start
        trail: list[tuple[int, int]] = []  # (key, brace index or -1) per stop
        tail = -1
        while True:
            parse_budget.checkpoint()
            stop = self._next_stop(state, i)
            if stop < 0:
                break
            key = stop * 6 + state
            known = first_brace.get(key)
            if known is not None:
                tail = known
                break

            brace = -1
            ch = content[stop]
            following = content[stop + 1:stop + 2]
            i = stop + 1
            if state == _RAZOR_CODE:
                if ch == "/":
                    if following == "/":
                        state, i = _RAZOR_LINE_COMMENT, stop + 2
                    elif following == "*":
                        state, i = _RAZOR_BLOCK_COMMENT, stop + 2
                elif ch == "@":
                    if following == '"':
                        state, i = _RAZOR_VERBATIM, stop + 2
                elif ch == "'":
                    state = _RAZOR_SINGLE
                elif ch == '"':
                    state = _RAZOR_DOUBLE
                else:
                    brace = len(self._pos)
                    self._pos.append(stop)
                    self._opens.append(ch == "{")
                    self._next.append(-1)
                    self._match.append(-1)
                    self._closer_from.append(-1)
            elif state == _RAZOR_LINE_COMMENT:
                state = _RAZOR_CODE
            elif state == _RAZOR_BLOCK_COMMENT:
                state, i = _RAZOR_CODE, stop + 2
            elif state == _RAZOR_VERBATIM:
                if following == '"':
                    i = stop + 2  # a doubled quote stays in the string
                else:
                    state = _RAZOR_CODE
            elif ch == "\\":
                i = stop + 2  # the escaped character is not read
            else:
                state = _RAZOR_CODE
            trail.append((key, brace))

        # Backwards, so every brace after this one already has its answer.
        upcoming = tail
        for key, brace in reversed(trail):
            parse_budget.checkpoint()
            if brace >= 0:
                self._next[brace] = upcoming
                if self._opens[brace]:
                    closer = self._closer_from[upcoming] if upcoming >= 0 else -1
                    self._match[brace] = closer
                    after = self._next[closer] if closer >= 0 else -1
                    self._closer_from[brace] = self._closer_from[after] if after >= 0 else -1
                else:
                    self._closer_from[brace] = brace
                upcoming = brace
            first_brace[key] = upcoming


def _parse_lua_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Lua source files using tree-sitter.

    Lua uses a single ``function_declaration`` node for all named functions:
    - ``local function name(...)`` — local function, identifier child
    - ``function Module.name(...)`` — module function, dot_index_expression child
    - ``function Module:name(...)`` — OOP method, method_index_expression child

    Name resolution:
    - ``identifier``             → name as-is; kind = "function"
    - ``dot_index_expression``   → "Table.method"; kind = "method"
    - ``method_index_expression``→ "Table:method"; kind = "method"

    Preceding ``--`` line-comments are collected as docstrings.
    """
    from .grammar_pack import get_parser as _get_parser
    parser = _get_parser("lua")
    tree = parser.parse(source_bytes)

    symbols: list[Symbol] = []

    def _node_text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _resolve_name(name_node) -> tuple[str, str, Optional[str]]:
        """Return (name, qualified_name, parent) for a function name node."""
        ntype = name_node.type
        if ntype == "identifier":
            name = _node_text(name_node)
            return name, name, None
        elif ntype == "dot_index_expression":
            table_node = name_node.child_by_field_name("table")
            field_node = name_node.child_by_field_name("field")
            table = _node_text(table_node) if table_node else ""
            field = _node_text(field_node) if field_node else _node_text(name_node)
            return field, f"{table}.{field}", table or None
        elif ntype == "method_index_expression":
            table_node = name_node.child_by_field_name("table")
            method_node = name_node.child_by_field_name("method")
            table = _node_text(table_node) if table_node else ""
            method = _node_text(method_node) if method_node else _node_text(name_node)
            return method, f"{table}:{method}", table or None
        else:
            text = _node_text(name_node)
            return text, text, None

    def _collect_docstring(node) -> str:
        """Collect preceding -- comment siblings as a docstring."""
        comments: list[str] = []
        prev = node.prev_named_sibling
        while prev and prev.type == "comment":
            parse_budget.checkpoint()
            raw = _node_text(prev)
            line = raw.lstrip("-").strip()
            comments.insert(0, line)
            prev = prev.prev_named_sibling
        return "\n".join(comments) if comments else ""

    def _walk(node) -> None:
        if node.type == "function_declaration":
            _extract_lua_function(node)
        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    def _extract_lua_function(node) -> None:
        name_node = None
        params_node = None
        is_local = False

        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "local":
                is_local = True
            elif child.type in ("identifier", "dot_index_expression", "method_index_expression"):
                name_node = child
            elif child.type == "parameters":
                params_node = child

        if name_node is None:
            return

        name, qualified_name, parent = _resolve_name(name_node)
        if not name:
            return

        kind = "method" if name_node.type in ("dot_index_expression", "method_index_expression") else "function"
        params_text = _node_text(params_node) if params_node else "()"
        prefix = "local function" if is_local else "function"
        signature = f"{prefix} {qualified_name}{params_text}"
        docstring = _collect_docstring(node)

        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, kind),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind=kind,
            language="lua",
            signature=signature,
            docstring=docstring,
            parent=parent,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    _walk(tree.root_node)
    symbols.sort(key=lambda s: s.line)
    return symbols


def _parse_luau_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Luau (Roblox) source files using tree-sitter.

    Luau is Roblox's typed superset of Lua.  Function declarations use the
    same ``function_declaration`` node type as Lua, with ``name``,
    ``parameters``, and ``body`` named fields:

    - ``local function name(p: T): R`` — local function, ``identifier`` name child
    - ``function Module.name(p: T): R`` — module function, ``dot_index_expression``
    - ``function Module:name(p: T): R`` — OOP method, ``method_index_expression``

    Additionally, Luau supports:
    - ``type_definition`` — ``type Foo = ...`` and ``export type Foo = ...``
      with an ``identifier`` name child
    - Typed parameters and return type annotations (captured in signature text)

    Preceding ``--`` line-comments are collected as docstrings.
    """
    from .grammar_pack import get_parser as _get_parser
    parser = _get_parser("luau")
    tree = parser.parse(source_bytes)

    symbols: list[Symbol] = []

    def _node_text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _resolve_name(name_node) -> tuple[str, str, Optional[str]]:
        """Return (name, qualified_name, parent) for a function name node."""
        ntype = name_node.type
        if ntype == "identifier":
            name = _node_text(name_node)
            return name, name, None
        elif ntype == "dot_index_expression":
            table_node = name_node.child_by_field_name("table")
            field_node = name_node.child_by_field_name("field")
            table = _node_text(table_node) if table_node else ""
            field = _node_text(field_node) if field_node else _node_text(name_node)
            return field, f"{table}.{field}", table or None
        elif ntype == "method_index_expression":
            table_node = name_node.child_by_field_name("table")
            method_node = name_node.child_by_field_name("method")
            table = _node_text(table_node) if table_node else ""
            method = _node_text(method_node) if method_node else _node_text(name_node)
            return method, f"{table}:{method}", table or None
        else:
            text = _node_text(name_node)
            return text, text, None

    def _collect_docstring(node) -> str:
        """Collect preceding -- comment siblings as a docstring."""
        comments: list[str] = []
        prev = node.prev_named_sibling
        while prev and prev.type == "comment":
            parse_budget.checkpoint()
            raw = _node_text(prev)
            line = raw.lstrip("-").strip()
            comments.insert(0, line)
            prev = prev.prev_named_sibling
        return "\n".join(comments) if comments else ""

    def _walk(node) -> None:
        if node.type == "function_declaration":
            _extract_luau_function(node)
        elif node.type == "type_definition":
            _extract_luau_type(node)
        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    def _extract_luau_function(node) -> None:
        name_node = None
        params_node = None
        is_local = False

        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "local":
                is_local = True
            elif child.type in ("identifier", "dot_index_expression", "method_index_expression") and name_node is None:
                name_node = child
            elif child.type == "parameters":
                params_node = child

        if name_node is None:
            return

        name, qualified_name, parent = _resolve_name(name_node)
        if not name:
            return

        kind = "method" if name_node.type in ("dot_index_expression", "method_index_expression") else "function"
        params_text = _node_text(params_node) if params_node else "()"
        prefix = "local function" if is_local else "function"

        # Capture return type annotation if present (between params ')' and 'block').
        # The AST places a ':' token, then a type node (identifier, builtin_type,
        # object_type, union_type, etc.) between the parameters and the block.
        # Skip comment nodes that may appear in the same region.
        return_type = ""
        seen_params = False
        seen_colon = False
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "parameters":
                seen_params = True
                seen_colon = False
            elif seen_params and child.type == ":":
                seen_colon = True
            elif seen_params and child.type in ("block", "end"):
                break
            elif seen_params and child.type == "comment":
                continue
            elif seen_params and seen_colon:
                return_type = _node_text(child)
                break

        signature = f"{prefix} {qualified_name}{params_text}"
        if return_type:
            signature += f": {return_type}"
        docstring = _collect_docstring(node)

        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, kind),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind=kind,
            language="luau",
            signature=signature,
            docstring=docstring,
            parent=parent,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _extract_luau_type(node) -> None:
        """Extract ``type Foo = ...`` and ``export type Foo = ...`` definitions."""
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return

        name = _node_text(name_node)
        if not name:
            return

        is_export = any(child.type == "export" for child in node.children)
        prefix = "export type" if is_export else "type"

        # Build a compact signature from the full node text (first line only for brevity)
        full_text = _node_text(node)
        first_line = full_text.split("\n", 1)[0].rstrip()
        signature = first_line

        docstring = _collect_docstring(node)

        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="type",
            language="luau",
            signature=signature,
            docstring=docstring,
            parent=None,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    _walk(tree.root_node)
    symbols.sort(key=lambda s: s.line)
    return symbols


_HASKELL_COMMENT_NODES = frozenset({"comment", "haddock"})
# The environment is named `code` exactly: options or whitespace may follow the
# brace, another letter may not (`\\begin{codeblock}` is someone's prose).
_HASKELL_CODE_MARKER = re.compile(rb"\\(begin|end)\{code\}(?=$|[\[\s])")
_HASKELL_BODY_NODES = frozenset({"class_declarations", "instance_declarations"})
_HASKELL_SIGNATURE_MAX = 200


def _unlit_haskell(source_bytes: bytes) -> bytes:
    """Blank the prose of a literate Haskell file, keeping every byte offset.

    Both literate styles: bird tracks (code lines start with ``>``) and
    ``\\begin{code}`` blocks. Prose becomes spaces and a bird track becomes a
    space, so lines, columns and byte offsets of the code are unchanged and a
    symbol's span still indexes the ORIGINAL file.
    """
    out: list[bytes] = []
    in_block = False
    for line in source_bytes.splitlines(keepends=True):
        parse_budget.checkpoint()
        body = line.rstrip(b"\r\n")
        ending = line[len(body):]
        stripped = body.strip()
        marker = _HASKELL_CODE_MARKER.match(stripped)
        if marker is not None:
            in_block, keep = marker.group(1) == b"begin", b" " * len(body)
        elif in_block:
            keep = body
        elif body.startswith(b">"):
            keep = b" " + body[1:]
        else:
            keep = b" " * len(body)
        out.append(keep + ending)
    return b"".join(out)


def _parse_haskell_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Haskell source (#722).

    The generic walk cannot express three things this grammar does:

    - One function is N sibling nodes: an optional ``signature`` and one
      ``function`` (or, with no arguments, ``bind``) per pattern-matched
      clause. They are merged into one symbol spanning all of them.
    - A class method is often a ``signature`` and nothing else, so inside
      ``class_declarations`` a signature alone is a method.
    - The ``->`` of a type is also a node called ``function``. It has no
      ``name`` field, which is what keeps it out.

    ⚠ Which node types are read, their kinds and their name fields all come
    from ``HASKELL_SPEC``. A node type hardcoded here would make the spec a
    second copy that nothing consults, and ``test_declared_forms_extract.py``
    fails on exactly that: it removes each spec entry and requires the symbol
    to disappear.

    ``where``/``let`` bindings are locals and are never visited: only the
    module's ``declarations`` and a class or instance body are read.
    ⚠ Not indexed, because the grammar gives them no ``name`` field or the spec
    does not declare them: an operator defined INFIX (``x |> f = ...``; the
    prefix form ``(|>) x f = ...`` has a name and is indexed), a pattern
    binding (``(p, q) = ...``), type and data families, an associated type in
    a class, ``foreign import`` and Template Haskell splices. In
    ``a, b :: Int`` the signature joins ``a`` only.
    """
    from .grammar_pack import get_parser as _get_parser

    # Two views of one file, byte for byte the same length. TEXT (names,
    # signatures, docstrings) is read from the unlit view, or a several-line
    # signature in a bird-track file publishes its `>` characters; SPANS and
    # hashes are read from the original, which is what a caller slices.
    literate = filename.lower().endswith(".lhs")
    code_bytes = _unlit_haskell(source_bytes) if literate else source_bytes
    tree = _get_parser("haskell").parse(code_bytes)
    symbols: list[Symbol] = []
    spec = LANGUAGE_REGISTRY["haskell"]
    kinds = spec.symbol_node_types
    equation_nodes = {nt for nt, kind in kinds.items() if kind == "function"}

    def _name(node):
        field = spec.name_fields.get(node.type)
        return node.child_by_field_name(field) if field else None

    def _text(node) -> str:
        return code_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _code(node, end_byte: Optional[int] = None) -> str:
        """A node's text with every comment inside it removed, from the tree
        and not by pattern: `where` or `=` inside a comment is not syntax."""
        end = node.end_byte if end_byte is None else end_byte
        cuts: list[tuple[int, int]] = []

        def _collect(n) -> None:
            for child in n.children:
                parse_budget.checkpoint()
                if child.start_byte >= end:
                    break
                if child.type in _HASKELL_COMMENT_NODES:
                    cuts.append((child.start_byte, min(child.end_byte, end)))
                else:
                    _collect(child)

        _collect(node)
        parts: list[bytes] = []
        at = node.start_byte
        for start, stop in cuts:
            parse_budget.checkpoint()
            parts.append(code_bytes[at:start])
            at = stop
        parts.append(code_bytes[at:end])
        text = " ".join(b" ".join(parts).decode("utf-8", errors="replace").split())
        if len(text) > _HASKELL_SIGNATURE_MAX:
            text = text[:_HASKELL_SIGNATURE_MAX].rstrip() + " ..."
        return text

    def _docstring(node) -> str:
        comments: list[str] = []
        prev = node.prev_named_sibling
        if prev is None and node.parent is not None:
            # The comment above a module's FIRST declaration is a sibling of
            # `declarations`, not a child of it.
            prev = node.parent.prev_named_sibling
        while prev is not None and prev.type in _HASKELL_COMMENT_NODES:
            parse_budget.checkpoint()
            comments.insert(0, _text(prev).strip())
            prev = prev.prev_named_sibling
        # Read line by line, because the grammar merges adjacent `--` lines
        # into ONE node. `-- ^` documents the item BEFORE it: reading it
        # forwards would publish someone else's documentation as this one's,
        # so a `^` line discards what was gathered and mutes its continuation
        # lines until a `|` line (or a new comment) points forwards again.
        lines: list[str] = []
        for raw in comments:
            parse_budget.checkpoint()
            forwards = True
            if raw.startswith("{-") and raw.endswith("-}"):
                raw = raw[2:-2]
            for line in raw.splitlines():
                parse_budget.checkpoint()
                body = line.strip().lstrip("-").strip()
                if body.startswith("^"):
                    forwards = False
                    lines.clear()
                    continue
                if body.startswith("|"):
                    forwards = True
                    body = body[1:].strip()
                if forwards and body:
                    lines.append(body)
        return "\n".join(lines)

    def _emit(first, last, name: str, kind: str, parent: Optional[Symbol], signature: str) -> Symbol:
        qualified = f"{parent.qualified_name}.{name}" if parent else name
        body = source_bytes[first.start_byte:last.end_byte]
        symbol = Symbol(
            id=make_symbol_id(filename, qualified, kind),
            file=filename,
            name=name,
            qualified_name=qualified,
            kind=kind,
            language="haskell",
            signature=" ".join(signature.split()),
            docstring=_docstring(first),
            parent=parent.id if parent else None,
            line=first.start_point[0] + 1,
            end_line=last.end_point[0] + 1,
            byte_offset=first.start_byte,
            byte_length=len(body),
            content_hash=compute_content_hash(body),
        )
        symbols.append(symbol)
        return symbol

    def _equations(body, kind: str, parent: Optional[Symbol]) -> None:
        """Group a run of same-named signature/clause siblings into one symbol."""
        parse_budget.checkpoint()
        group: list = []
        group_name: Optional[str] = None

        def _flush() -> None:
            if not group:
                return
            has_clause = any(n.type in equation_nodes for n in group)
            # A bare top-level signature declares nothing a caller can reach.
            if has_clause or parent is not None:
                # A signature may run over several lines; a clause's first
                # line stands in when the function has no signature.
                first = group[0]
                _emit(first, group[-1], group_name, kind, parent,
                      _code(first) if first.type == "signature"
                      else _text(first).splitlines()[0])
            group.clear()

        for child in body.named_children:
            parse_budget.checkpoint()
            if child.type in _HASKELL_COMMENT_NODES:
                continue
            # A signature is glue, not a declared form: it only ever joins or
            # opens a group, and a group with no clause is a method or nothing.
            name_node = (
                child.child_by_field_name("name") if child.type == "signature"
                else _name(child) if child.type in equation_nodes else None
            )
            named = name_node is not None
            if named and group and _text(name_node) == group_name:
                group.append(child)
                continue
            _flush()
            if named:
                group_name = _text(name_node)
                group.append(child)
            else:
                _declaration(child)
        _flush()

    def _declaration(node) -> None:
        parse_budget.checkpoint()
        kind = kinds.get(node.type)
        name_node = _name(node)
        if kind is None or name_node is None:
            return
        if kind == "type":
            # The whole declaration, comments removed, capped: a type's
            # constructors ARE its signature, and may run over many lines.
            _emit(node, node, _text(name_node), kind, None, _code(node))
        elif kind == "class":
            # A class or instance head may run over several lines; it ends
            # where the body node starts, or is the whole node with no body.
            body = next(
                (c for c in node.named_children if c.type in _HASKELL_BODY_NODES), None
            )
            head = _code(node, body.start_byte if body is not None else None)
            name = _text(name_node)
            if node.type == "instance":
                # `instance Shape A` and `instance Shape B` are two owners.
                patterns = next(
                    (c for c in node.named_children if c.type == "type_patterns"), None
                )
                if patterns is not None:
                    name = f"{name} {' '.join(_text(patterns).split())}"
            owner = _emit(node, node, name, kind, None, head)
            for child in node.named_children:
                parse_budget.checkpoint()
                if child.type in ("class_declarations", "instance_declarations"):
                    _equations(child, "method", owner)

    for top in tree.root_node.named_children:
        parse_budget.checkpoint()
        if top.type == "declarations":
            _equations(top, "function", None)

    return symbols


def _parse_erlang_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Erlang source files using tree-sitter.

    Erlang's grammar surfaces the following top-level forms in source_file:

    - ``fun_decl``   — one node per *clause* (multi-clause functions produce
                       multiple nodes).  Name = first ``atom`` in the first
                       ``function_clause``.  Arity = named-child count of
                       ``expr_args``.  Only the first clause for a given
                       (name, arity) pair is emitted; subsequent clauses are
                       merged by incrementing the end-line to cover the whole
                       function body.
    - ``type_alias`` / ``opaque`` — type definitions.  Name from
                       ``type_name → atom``.
    - ``record_decl``— record (struct-like) declarations.  Name from first
                       ``atom`` named child.
    - ``pp_define``  — macro constants.  Name from ``macro_lhs → var/atom``.

    Docstrings are collected from preceding ``comment`` siblings (``%% …``).
    """
    from .grammar_pack import get_parser as _get_parser

    parser = _get_parser("erlang")
    tree = parser.parse(source_bytes)

    symbols: list[Symbol] = []
    # Track (name, arity) to deduplicate multi-clause fun_decls.
    # Maps (name, arity) -> index into symbols list for end_line update.
    seen_funs: dict[tuple[str, int], int] = {}

    def _node_text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _collect_docstring(node) -> str:
        """Collect preceding %% comment siblings as a docstring."""
        lines: list[str] = []
        prev = node.prev_named_sibling
        while prev and prev.type == "comment":
            parse_budget.checkpoint()
            raw = _node_text(prev).lstrip("%").strip()
            # Strip @doc / @spec tags (EDoc convention)
            if raw.startswith("@doc"):
                raw = raw[4:].strip()
            lines.insert(0, raw)
            prev = prev.prev_named_sibling
        return "\n".join(lines) if lines else ""

    def _extract_fun_decl(node) -> None:
        # Get the first function_clause named child
        clause = None
        for child in node.named_children:
            parse_budget.checkpoint()
            if child.type == "function_clause":
                clause = child
                break
        if clause is None:
            return

        # Name = first atom named child of clause
        name_node = None
        args_node = None
        for child in clause.named_children:
            parse_budget.checkpoint()
            if child.type == "atom" and name_node is None:
                name_node = child
            elif child.type == "expr_args" and args_node is None:
                args_node = child

        if name_node is None:
            return

        name = _node_text(name_node)
        arity = len(args_node.named_children) if args_node else 0
        args_text = _node_text(args_node) if args_node else "()"

        key = (name, arity)
        if key in seen_funs:
            # Update end_line of the existing symbol to cover this clause
            idx = seen_funs[key]
            end_row, _ = node.end_point
            existing = symbols[idx]
            symbols[idx] = Symbol(
                id=existing.id,
                file=existing.file,
                name=existing.name,
                qualified_name=existing.qualified_name,
                kind=existing.kind,
                language=existing.language,
                signature=existing.signature,
                docstring=existing.docstring,
                parent=existing.parent,
                line=existing.line,
                end_line=end_row + 1,
                byte_offset=existing.byte_offset,
                byte_length=(node.end_byte - existing.byte_offset),
                content_hash=existing.content_hash,
            )
            return

        signature = f"{name}{args_text}"
        docstring = _collect_docstring(node)
        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        idx = len(symbols)
        seen_funs[key] = idx
        symbols.append(Symbol(
            id=make_symbol_id(filename, f"{name}/{arity}", "function"),
            file=filename,
            name=name,
            qualified_name=f"{name}/{arity}",
            kind="function",
            language="erlang",
            signature=signature,
            docstring=docstring,
            parent=None,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _extract_type(node) -> None:
        """Handle type_alias and opaque nodes."""
        type_name_node = None
        for child in node.named_children:
            parse_budget.checkpoint()
            if child.type == "type_name":
                type_name_node = child
                break
        if type_name_node is None:
            return

        atom_node = None
        for child in type_name_node.named_children:
            parse_budget.checkpoint()
            if child.type == "atom":
                atom_node = child
                break
        if atom_node is None:
            return

        name = _node_text(atom_node)
        type_sig = _node_text(type_name_node)
        docstring = _collect_docstring(node)
        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="type",
            language="erlang",
            signature=f"-type {type_sig}",
            docstring=docstring,
            parent=None,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _extract_record(node) -> None:
        """Handle record_decl nodes (struct-like)."""
        atom_node = None
        for child in node.named_children:
            parse_budget.checkpoint()
            if child.type == "atom":
                atom_node = child
                break
        if atom_node is None:
            return

        name = _node_text(atom_node)
        docstring = _collect_docstring(node)
        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="type",
            language="erlang",
            signature=f"-record({name}, ...)",
            docstring=docstring,
            parent=None,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _extract_define(node) -> None:
        """Handle pp_define (macro constant) nodes."""
        macro_lhs = None
        for child in node.named_children:
            parse_budget.checkpoint()
            if child.type == "macro_lhs":
                macro_lhs = child
                break
        if macro_lhs is None:
            return

        # macro_lhs contains a var or atom for the macro name
        name_node = None
        for child in macro_lhs.named_children:
            parse_budget.checkpoint()
            if child.type in ("var", "atom"):
                name_node = child
                break
        if name_node is None:
            return

        name = _node_text(name_node)
        full_text = _node_text(node)
        # Trim trailing '.' for a cleaner signature
        signature = full_text.rstrip(".")
        docstring = _collect_docstring(node)
        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]

        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename,
            name=name,
            qualified_name=name,
            kind="constant",
            language="erlang",
            signature=signature,
            docstring=docstring,
            parent=None,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    for node in tree.root_node.named_children:
        parse_budget.checkpoint()
        if node.type == "fun_decl":
            _extract_fun_decl(node)
        elif node.type in ("type_alias", "opaque"):
            _extract_type(node)
        elif node.type == "record_decl":
            _extract_record(node)
        elif node.type == "pp_define":
            _extract_define(node)

    symbols.sort(key=lambda s: s.line)
    return symbols


def _parse_fortran_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Fortran source files using tree-sitter.

    Handles free-form and fixed-form Fortran (F77–F2018).  The grammar's
    ``translation_unit`` root contains:

    - ``function`` / ``subroutine`` — top-level procedures.  Name from the
      inner ``function_statement`` / ``subroutine_statement`` → ``name`` field.
    - ``module`` — namespace/container.  Extracted as kind ``"class"``.
      Procedures inside ``internal_procedures`` are extracted as kind
      ``"method"`` with the module name as parent.  ``derived_type_definition``
      nodes inside the module become ``"type"`` symbols.  ``variable_declaration``
      nodes with a ``parameter`` qualifier become ``"constant"`` symbols.
    - ``program`` — top-level program block.  Extracted as kind ``"class"``
      so it appears in outlines; its ``contains`` procedures are extracted
      as ``"method"`` symbols.

    Preceding ``!`` comments are collected as docstrings.
    """
    from .grammar_pack import get_parser as _get_parser

    parser = _get_parser("fortran")
    tree = parser.parse(source_bytes)

    symbols: list[Symbol] = []

    def _node_text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _collect_docstring(node) -> str:
        """Collect preceding ! comment siblings as a docstring."""
        lines: list[str] = []
        prev = node.prev_named_sibling
        while prev and prev.type == "comment":
            parse_budget.checkpoint()
            raw = _node_text(prev).lstrip("!").strip()
            lines.insert(0, raw)
            prev = prev.prev_named_sibling
        return "\n".join(lines) if lines else ""

    def _make_sym(
        node,
        name: str,
        qualified_name: str,
        kind: str,
        signature: str,
        docstring: str,
        parent: Optional[str],
    ) -> None:
        row, _ = node.start_point
        end_row, _ = node.end_point
        sym_bytes = source_bytes[node.start_byte:node.end_byte]
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified_name, kind),
            file=filename,
            name=name,
            qualified_name=qualified_name,
            kind=kind,
            language="fortran",
            signature=signature,
            docstring=docstring,
            parent=parent,
            line=row + 1,
            end_line=end_row + 1,
            byte_offset=node.start_byte,
            byte_length=len(sym_bytes),
            content_hash=compute_content_hash(sym_bytes),
        ))

    def _extract_procedure(node, parent_name: Optional[str] = None) -> None:
        """Extract a function or subroutine node."""
        stmt_type = "function_statement" if node.type == "function" else "subroutine_statement"
        stmt = next((c for c in node.named_children if c.type == stmt_type), None)
        if stmt is None:
            return

        name_node = stmt.child_by_field_name("name")
        params_node = stmt.child_by_field_name("parameters")
        if name_node is None:
            return

        name = _node_text(name_node)
        params = _node_text(params_node) if params_node else "()"
        kind = "method" if parent_name else "function"
        qualified_name = f"{parent_name}::{name}" if parent_name else name
        keyword = "function" if node.type == "function" else "subroutine"
        signature = f"{keyword} {name}{params}"
        docstring = _collect_docstring(node)

        _make_sym(node, name, qualified_name, kind, signature, docstring, parent_name)

    def _extract_derived_type(node, parent_name: Optional[str] = None) -> None:
        """Extract a derived_type_definition node."""
        stmt = next((c for c in node.named_children if c.type == "derived_type_statement"), None)
        if stmt is None:
            return

        # Name is in a type_name child of the statement
        type_name_node = next(
            (c for c in stmt.named_children if c.type == "type_name"),
            None,
        )
        if type_name_node is None:
            return

        name = _node_text(type_name_node).strip()
        qualified_name = f"{parent_name}::{name}" if parent_name else name
        signature = f"type :: {name}"
        docstring = _collect_docstring(node)

        _make_sym(node, name, qualified_name, "type", signature, docstring, parent_name)

    def _is_parameter_decl(node) -> bool:
        """Return True if a variable_declaration has a 'parameter' qualifier."""
        return any(
            c.type == "type_qualifier" and _node_text(c).strip().lower() == "parameter"
            for c in node.named_children
        )

    def _extract_parameter_constants(node, parent_name: Optional[str] = None) -> None:
        """Extract named constants from a variable_declaration with parameter qualifier."""
        for child in node.named_children:
            parse_budget.checkpoint()
            if child.type == "init_declarator":
                id_node = child.child_by_field_name("name")
                if id_node is None:
                    # Fallback: first identifier named child
                    id_node = next(
                        (c for c in child.named_children if c.type == "identifier"),
                        None,
                    )
                if id_node is None:
                    continue
                name = _node_text(id_node).strip()
                qualified_name = f"{parent_name}::{name}" if parent_name else name
                signature = _node_text(node).strip()
                docstring = _collect_docstring(node)
                _make_sym(node, name, qualified_name, "constant", signature, docstring, parent_name)

    def _walk_scope(nodes, parent_name: Optional[str] = None) -> None:
        """Walk a sequence of nodes extracting symbols with an optional parent."""
        for node in nodes:
            parse_budget.checkpoint()
            if node.type in ("function", "subroutine"):
                _extract_procedure(node, parent_name)
            elif node.type == "derived_type_definition":
                _extract_derived_type(node, parent_name)
            elif node.type == "variable_declaration" and _is_parameter_decl(node):
                _extract_parameter_constants(node, parent_name)
            elif node.type == "internal_procedures":
                _walk_scope(node.named_children, parent_name)

    def _extract_module_or_program(node) -> None:
        """Extract a module or program block as a class-like container."""
        stmt_type = "module_statement" if node.type == "module" else "program_statement"
        stmt = next((c for c in node.named_children if c.type == stmt_type), None)
        if stmt is None:
            # Still recurse to catch nested procedures
            _walk_scope(node.named_children)
            return

        name_node = stmt.child_by_field_name("name") or next(
            (c for c in stmt.named_children if c.type == "name"), None
        )
        if name_node is None:
            _walk_scope(node.named_children)
            return

        name = _node_text(name_node).strip()
        keyword = "module" if node.type == "module" else "program"
        signature = f"{keyword} {name}"
        docstring = _collect_docstring(node)
        _make_sym(node, name, name, "class", signature, docstring, None)

        # Recurse into the module/program body with this name as parent
        _walk_scope(node.named_children, parent_name=name)

    # Walk translation_unit top-level children
    for node in tree.root_node.named_children:
        parse_budget.checkpoint()
        if node.type in ("function", "subroutine"):
            _extract_procedure(node, parent_name=None)
        elif node.type in ("module", "program"):
            _extract_module_or_program(node)
        elif node.type == "derived_type_definition":
            _extract_derived_type(node)
        elif node.type == "variable_declaration" and _is_parameter_decl(node):
            _extract_parameter_constants(node)

    symbols.sort(key=lambda s: s.line)
    return symbols


def _split_sql_qualified_name(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    closer: Optional[str] = None
    i = 0
    n = len(text)
    while i < n:
        parse_budget.checkpoint()
        ch = text[i]
        if closer is not None:
            if ch == closer:
                if i + 1 < n and text[i + 1] == closer:
                    buf.append(ch)
                    i += 2
                    continue
                closer = None
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            closer = "]"
            i += 1
            continue
        if ch in ('"', "'", "`"):
            closer = ch
            i += 1
            continue
        if ch == ".":
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        if ch == "]":
            # Grammar leaves stray closers.
            i += 1
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _clean_sql_name(text: str) -> str:
    parts = _split_sql_qualified_name(text)
    return ".".join(parts) if parts else text.strip()


_SQL_MASK_COMMENT_OPENERS_RE = re.compile(rb"--|/\*|\[")
# T-SQL bracket identifier, `]]` escaping `]`. One line only: with no closer
# on the line no later `[` on it has one either, so an unmatched `[` cannot
# swallow the file.
_SQL_MASK_BRACKET_RE = re.compile(rb"\[(?:[^\]\r\n]|\]\])*\]")
_SQL_STRING_LITERAL_RE = re.compile(rb"'[^']*(?:''[^']*)*'?")
_SQL_NOT_NEWLINE_RE = re.compile(rb"[^\n]")
# `SET QUOTED_IDENTIFIER OFF` makes "..." a STRING LITERAL rather than a quoted
# identifier -- the Sybase ASE default, and emitted verbatim at the top of most
# SSMS scripts.  Without tracking it, a double-quoted string containing the
# words CREATE PROCEDURE was scanned as real source and became a phantom symbol.
_SQL_MASK_OPENERS_RE = re.compile(
    rb"--|/\*|'|\[|\"|\bSET\s+QUOTED_IDENTIFIER\s+(?:ON|OFF)\b", re.IGNORECASE
)
_SQL_DOUBLE_QUOTED_LITERAL_RE = re.compile(rb'"[^"]*(?:""[^"]*)*"?')


def _sql_blank(out: bytearray, lo: int, hi: int) -> None:
    """Blank ``out[lo:hi]`` to spaces, keeping newlines so line numbers hold."""
    out[lo:hi] = _SQL_NOT_NEWLINE_RE.sub(b" ", bytes(out[lo:hi]))


def _mask_sql_noise(src: bytes, mask_strings: bool = True) -> bytes:
    """Length-preserving; offsets index the original.

    ⚠ Double quotes are masked only while ``SET QUOTED_IDENTIFIER OFF`` is in
    effect, because that setting is precisely what decides whether ``"..."`` is
    a string or an identifier.  The scan starts in the ON state: assuming OFF
    would mask ``"dbo"."Name"`` -- a real object -- out of existence, which is a
    worse failure than the phantom symbol this prevents.
    """
    out = bytearray(src)
    openers = _SQL_MASK_OPENERS_RE if mask_strings else _SQL_MASK_COMMENT_OPENERS_RE
    i = 0
    n = len(src)
    quoted_identifier_on = True
    while i < n:
        parse_budget.checkpoint()
        opener = openers.search(src, i)
        if opener is None:
            break
        start = opener.start()
        kind = opener.group()
        if kind == b"--":
            end = src.find(b"\n", start)
            end = n if end < 0 else end
        elif kind == b"/*":
            close = src.find(b"*/", start + 2)
            end = n if close < 0 else close + 2
        elif kind == b"[":
            ident = _SQL_MASK_BRACKET_RE.match(src, start)
            if ident is None:
                newline = src.find(b"\n", start)
                i = n if newline < 0 else newline
                continue
            # Opaque: an apostrophe or `--` inside brackets opens nothing. The
            # brackets stay so a masked name still reads as an identifier.
            if mask_strings:
                out[start + 1:ident.end() - 1] = b"_" * (ident.end() - start - 2)
            i = ident.end()
            continue
        elif kind == b"'":
            literal = _SQL_STRING_LITERAL_RE.match(src, start)
            end = literal.end() if literal else start + 1
        elif kind == b'"':
            if quoted_identifier_on:
                i = start + 1
                continue
            double = _SQL_DOUBLE_QUOTED_LITERAL_RE.match(src, start)
            end = double.end() if double else start + 1
        else:  # SET QUOTED_IDENTIFIER ON|OFF
            quoted_identifier_on = kind.split()[-1].upper() == b"ON"
            i = opener.end()
            continue
        out[start:end] = _SQL_NOT_NEWLINE_RE.sub(b" ", src[start:end])
        i = end
    return bytes(out)


_SQL_IDENT_PART = rb"(?:\[[^\]]*\]|\"[^\"]*\"|'[^']*'|`[^`]*`|[A-Za-z_#][\w$#@]*)"
_SQL_OBJECT_NAME_RE = re.compile(
    rb"\s*(" + _SQL_IDENT_PART + rb"(?:\s*\.\s*" + _SQL_IDENT_PART + rb")*)"
)
# Whitespace runs stay unambiguous: linear.
_SQL_DEFINER_PART = rb"(?:`[^`\r\n]*`|\"[^\"\r\n]*\"|'[^'\r\n]*'|[\w$.%-]+)"
_SQL_DEFINER_VALUE = (
    rb"(?:"
    + _SQL_DEFINER_PART
    + rb"(?:\s*@(?:\s*"
    + _SQL_DEFINER_PART
    + rb")?)?|@(?:\s*"
    + _SQL_DEFINER_PART
    + rb")?)(?:\s*\(\s*\))?"
)
# ⚠ Both re-definition spellings: T-SQL says OR ALTER, PostgreSQL and Oracle say
# OR REPLACE.
_SQL_REDEFINE = rb"(?:OR\s+(?:ALTER|REPLACE)\s+)?"
# ⚠ FUNCTION is in here as a FALLBACK, not a replacement.  The grammar parses
# plain scalar UDFs and gives a richer signature (parameters, RETURNS type), and
# `_parse_sql_symbols` keeps whatever the grammar already produced.  What it
# cannot parse is a T-SQL function with a BEGIN...END body -- including the
# table-valued `RETURNS @r TABLE` form -- and those are what the scan recovers.
_SQL_ROUTINE_HEADER_RE = re.compile(
    rb"\b(?P<verb>CREATE|ALTER)\s+"
    + _SQL_REDEFINE
    + rb"(?:DEFINER\s*=\s*" + _SQL_DEFINER_VALUE + rb"\s+)?"
    rb"(?:(?:NON)?EDITIONABLE\s+|CONSTRAINT\s+)?"
    # PROCEDURE before PROC: longest wins.
    # Single \s: runs eat masked names.
    rb"(?P<kw>PROCEDURE|PROC|TRIGGER|FUNCTION)\s"
    rb"(?:\s*IF\s+NOT\s+EXISTS\s)?",
    re.IGNORECASE,
)
_SQL_TRIGGER_EVENT = (
    rb"(?:INSERT|DELETE|TRUNCATE|UPDATE(?:\s+OF\s+"
    + _SQL_IDENT_PART
    + rb"(?:\s*,\s*"
    + _SQL_IDENT_PART
    + rb")*)?)"
)
_SQL_TRIGGER_ON_RE = re.compile(
    rb"\s*(?:(?:BEFORE|AFTER|INSTEAD\s+OF)\s+"
    + _SQL_TRIGGER_EVENT
    + rb"(?:\s+OR\s+"
    + _SQL_TRIGGER_EVENT
    + rb")*\s+)?ON\b",
    re.IGNORECASE,
)
_SQL_PROC_NUMBER_RE = re.compile(rb"\s*;\s*\d+")
# `GO N` repeats the batch N times and `GO;` is accepted by every client that
# accepts `GO`; both are separators.  Matching only bare `GO` left the previous
# batch's byte range running on into the separator line.
# A lone `/` is Oracle/PL-SQL's batch terminator and behaves exactly like GO:
# no grammar rule, so an unhandled one swallowed the rest of the file.  Measured
# on sakila's Oracle schema: 1 table of 16 before, because everything after the
# first `/` was inside one ERROR node.
_SQL_BATCH_SEPARATOR_RE = re.compile(
    rb"^[ \t]*(?:GO(?:[ \t]+\d+)?[ \t]*;?|/)[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE,
)
_SQL_BODY_START_RE = re.compile(rb"\bAS\b", re.IGNORECASE)
# Statements that cannot legally be nested inside a routine body: each must be
# the first statement of its batch.  CREATE TABLE and CREATE INDEX are absent
# ON PURPOSE -- both appear inside real procedure bodies in the wild (a
# `CREATE TABLE #Temp` at column 0 is common), so treating either as a
# top-level boundary would truncate real routines.
_SQL_NON_NESTABLE_CREATE_RE = re.compile(
    rb"\bCREATE\s+" + _SQL_REDEFINE
    + rb"(?:PROCEDURE|PROC|TRIGGER|VIEW|FUNCTION|SCHEMA)\b",
    re.IGNORECASE,
)
_SQL_PAREN_RE = re.compile(rb"[()]")


def _sql_paren_group_end(masked: bytes, open_at: int) -> Optional[int]:
    """End offset of the parenthesised group opened at ``open_at``, or None."""
    depth = 0
    for p in _SQL_PAREN_RE.finditer(masked, open_at):
        parse_budget.checkpoint()
        depth += 1 if p.group() == b"(" else -1
        if depth == 0:
            return p.end()
    return None


_SQL_TABLE_CHECK_RE = re.compile(
    rb"\bCONSTRAINT\s+" + _SQL_IDENT_PART + rb"\s+CHECK\s*\(", re.IGNORECASE
)
_SQL_TRAILING_SPACE_COMMA_RE = re.compile(rb",?[ \t\r\n]*\Z")


def _neutralize_sql_check_constraints(buf: bytes, masked: bytes) -> bytes:
    """Blank table-level ``CONSTRAINT x CHECK (...)`` out of the grammar's copy.

    ⚠ The grammar loses the WHOLE ``CREATE TABLE`` over the expression inside,
    and the trigger is narrow: measured, ``CHECK (a BETWEEN 1 AND 5)`` costs the
    table while ``CHECK (a IN (1, 2))`` and ``CHECK (a > 0)`` do not.  That is
    AdventureWorks' last three tables -- EmployeePayHistory, ProductInventory
    and Vendor -- each of which has a BETWEEN in a table-level CHECK.

    Blanking loses nothing: ``_scan_sql_constraints`` reads these from the
    ORIGINAL bytes, exactly as it does for ``ALTER TABLE``.

    ⚠ The separating comma goes too.  Leaving ``[a] int NOT NULL,`` followed by
    a blank run and then ``)`` is a trailing comma, which is its own parse
    error -- the fix would otherwise trade one failure for another.
    """
    if not _SQL_TABLE_CHECK_RE.search(masked):
        return buf
    out = bytearray(buf)
    prev_end = 0
    for m in _SQL_TABLE_CHECK_RE.finditer(masked):
        parse_budget.checkpoint()
        if m.start() < prev_end:
            continue  # inside a group already blanked
        end = _sql_paren_group_end(masked, m.end() - 1)
        if end is None:
            continue  # unbalanced -- leave it alone
        # Whitespace and one comma before the CONSTRAINT, searched only back
        # to the previous blanked group so the walk stays linear.
        lead = _SQL_TRAILING_SPACE_COMMA_RE.search(masked, prev_end, m.start())
        start = lead.start() if lead else m.start()
        _sql_blank(out, start, end)
        prev_end = end
    return bytes(out)


_SQL_BRACKET_IDENT_RE = re.compile(rb"\[(\w+)\]")
_SQL_PLAIN_WORD_RE = re.compile(rb"\w+")


def _neutralize_sql_bracket_identifiers(buf: bytes, masked: bytes) -> bytes:
    """Rewrite ``[Ident]`` to a plain identifier for the grammar's copy.

    ⚠⚠ The grammar mishandles bracket-quoted identifiers badly enough to lose
    the whole statement when one collides with a keyword.  Measured on Chinook's
    SQLite schema: a column named ``[Name]`` costs its entire ``CREATE TABLE``,
    and 4 of 11 tables were lost to exactly that.  The same table parses when
    the column is written ``Name`` without brackets, which is what this does.

    ⚠ Only ``[\\w+]`` is rewritten.  ``[Column 0]`` (a name containing a space)
    and anything else with punctuation inside are left alone deliberately --
    unbracketing those would change what the text MEANS, where unbracketing a
    plain word only changes how it is spelled.

    Length-preserving, like the other rewrites: the word plus the two spaces
    that replace the brackets.  Names are read back out of this buffer and go
    through ``_clean_sql_name``, which already collapses ``dbo  .  X`` to
    ``dbo.X``.
    """
    if not _SQL_BRACKET_IDENT_RE.search(masked):
        return buf
    out = bytearray(buf)
    for m in _SQL_BRACKET_IDENT_RE.finditer(masked):
        parse_budget.checkpoint()
        # The mask fills a bracketed name with `_` (so an apostrophe or a
        # keyword inside it opens and closes nothing); the word is read from
        # the ORIGINAL, and a name that is not a plain word stays bracketed.
        word = buf[m.start(1):m.end(1)]
        if not _SQL_PLAIN_WORD_RE.fullmatch(word):
            continue
        out[m.start():m.end()] = word + b"  "
    return bytes(out)


_SQL_CONDITIONAL_GUARD_RE = re.compile(
    rb"\bIF\s+(?:NOT\s+)?EXISTS\s*\(", re.IGNORECASE
)


def _neutralize_sql_conditional_guards(buf: bytes, masked: bytes) -> bytes:
    """Blank ``IF [NOT] EXISTS (...)`` guards out of the grammar's copy.

    Guarded DDL -- ``IF NOT EXISTS (SELECT ... ) CREATE INDEX ...`` -- is the
    house style of every migration script, and the grammar cannot parse the
    guard, so the CREATE it protects was lost with it.  Found twice
    independently: an indented ``CREATE UNIQUE INDEX`` in a migration, and ten
    of ten indexes in the reference dialect fixture ``add_index.sql``.

    Only the guard is blanked; the statement it guards is left untouched and
    parses on its own.  Length-preserving, for the reason given on the ``GO``
    rewrite.
    """
    if not _SQL_CONDITIONAL_GUARD_RE.search(masked):
        return buf
    out = bytearray(buf)
    prev_end = 0
    for m in _SQL_CONDITIONAL_GUARD_RE.finditer(masked):
        parse_budget.checkpoint()
        if m.start() < prev_end:
            continue  # nested inside a guard already blanked
        end = _sql_paren_group_end(masked, m.end() - 1)
        if end is None:
            continue  # unbalanced -- leave the source alone
        _sql_blank(out, m.start(), end)
        prev_end = end
    return bytes(out)


def _neutralize_sql_alter_statements(buf: bytes, masked: bytes) -> bytes:
    """Blank ``ALTER TABLE`` statements out of the copy handed to the grammar.

    The grammar has no rule for ``ALTER TABLE`` either, and an unparsed one does
    not fail quietly: it opens an ERROR node that swallows every statement after
    it.  Measured on the SSMS "Script Table as CREATE" layout -- table, three
    ALTERs, one index -- the index was lost even once ``GO`` was handled.

    Blanking is safe here in a way it would not be for any other statement:
    ``_scan_sql_constraints`` reads these from the ORIGINAL bytes, so nothing
    the grammar could have produced is thrown away.  Length is preserved for
    the same reason as the ``GO`` rewrite.

    ⚠ A statement ends at the next ``;`` or non-nestable CREATE, both located
    in ``masked`` once, up front, so many ALTERs stay linear in the batch.
    """
    if not _SQL_ALTER_TABLE_RE.search(masked):
        return buf
    out = bytearray(buf)
    n = len(buf)
    semis = [m.start() for m in _SQL_SEMICOLON_RE.finditer(masked)]
    creates = [m.start() for m in _SQL_NON_NESTABLE_CREATE_RE.finditer(masked)]
    for m in _SQL_ALTER_TABLE_RE.finditer(masked):
        parse_budget.checkpoint()
        stop = n
        k = bisect.bisect_left(semis, m.end())
        if k < len(semis):
            stop = semis[k]
        k = bisect.bisect_left(creates, m.end())
        if k < len(creates):
            stop = min(stop, creates[k])
        _sql_blank(out, m.start(), stop)
    return bytes(out)


_SQL_SEMICOLON_RE = re.compile(rb";")


def _sql_batch_spans(masked: bytes, total: int) -> list[tuple[int, int]]:
    """Byte spans of the batches a script is divided into by ``GO`` / ``/``.

    ⚠⚠ **Batches are parsed SEPARATELY, and that is the whole point.** The
    grammar does not skip what it cannot parse -- it opens an ERROR node that
    swallows everything after it -- so within ONE parse tree a single
    unsupported construct costs the rest of the file no matter what is
    rewritten around it. Rewriting ``GO`` to ``;`` was measured and is NOT
    enough: on AdventureWorks' own instawdb.sql one SQLCMD ``$(DatabaseName)``
    still cost all 71 CREATE TABLEs below it, because an ERROR node spans the
    substituted terminator happily. Parsing each batch on its own makes the
    blast radius exactly one batch -- the only bound that holds against
    constructs nobody has thought of yet.

    ⚠ Splitting is safe by construction: a batch separator cannot appear inside
    a statement, which is what makes it a separator.

    ⚠ Slices, not masked full-length buffers. Both were measured on
    instawdb.sql and give identical symbols; slicing costs 0.23s where blanking
    all-but-one-batch of a full copy costs 3.99s and grows as O(n^2).

    Spans come from ``masked``, so a ``GO`` in a comment or string is not one.
    """
    bounds = [0]
    for m in _SQL_BATCH_SEPARATOR_RE.finditer(masked):
        parse_budget.checkpoint()
        bounds += [m.start(), m.end()]
    bounds.append(total)
    return [
        (bounds[i], bounds[i + 1])
        for i in range(0, len(bounds) - 1, 2)
        if bounds[i + 1] > bounds[i]
    ]
_SQL_DELIMITER_LINE_RE = re.compile(
    rb"^[ \t]*DELIMITER[ \t]+(\S+)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
)
# The words that decide how a routine ends, read at parenthesis depth 0 so a
# parameter list or a trigger's WHEN (...) cannot answer for the body.
_SQL_HEADER_TOKEN_RE = re.compile(
    rb"(?P<open>\()|(?P<close>\))"
    rb"|(?P<dollar>(?<![\w$])\$(?:[A-Za-z_]\w*)?\$)"
    rb"|\b(?P<begin>BEGIN)\b"
    rb"(?!\s+(?:TRAN|TRANSACTION|WORK|DISTRIBUTED|DIALOG|CONVERSATION)\b)"
    rb"|\b(?P<decl>AS|IS|DECLARE)\b"
    rb"|(?P<semi>;)",
    re.IGNORECASE,
)
# Block depth. `END IF` / `END LOOP` / `END WHILE` / `END REPEAT` / `END FOR`
# close constructs that were never counted as openers; `END CASE` closes the
# CASE statement that was, read as ONE token so its CASE does not open a block
# again. The qualifier must share the END's line: in T-SQL
# `END` then `IF` on the next line is two statements.
_SQL_BLOCK_TOKEN_RE = re.compile(
    rb"\b(?:(?P<open>BEGIN(?!\s+(?:TRAN|TRANSACTION|WORK|DISTRIBUTED|DIALOG|CONVERSATION)\b)|CASE)"
    rb"|(?P<end>END(?![ \t]+(?:IF|LOOP|WHILE|REPEAT|FOR)\b)(?:[ \t]+CASE\b)?))\b",
    re.IGNORECASE,
)
# `END;` or `END name;`. T-SQL ends a block without a semicolon, and there the
# routine keeps running to `GO` or the next header.
_SQL_BLOCK_END_TAIL_RE = re.compile(
    rb"[ \t]*(?:[A-Za-z_#][\w$#]*|\"[^\"\r\n]*\"|`[^`\r\n]*`)?[ \t]*;"
)
_SQL_STRING_BODY_RE = re.compile(rb"\s*[eE]?'")
# What may sit between a dollar-quoted body and the `;` that ends the statement
# (`LANGUAGE plpgsql`, `SECURITY DEFINER`, `SET search_path = a`): never a
# parenthesis, a dollar quote, or the start of another statement.
_SQL_NOT_A_TAIL_RE = re.compile(
    rb"[()$]|\b(?:CREATE|ALTER|DROP|INSERT|SELECT|UPDATE|DELETE|GRANT|REVOKE"
    rb"|COMMENT|WITH|CALL|DO|BEGIN|END)\b",
    re.IGNORECASE,
)
_SQL_DOLLAR_TAIL_LIMIT = 500
# A PL/SQL declaration section: what follows `IS` / `AS` / `DECLARE` when the
# routine declares before its BEGIN. The shape is `name [CONSTANT] type` then
# `:=`, `DEFAULT`, `NOT NULL` or `;`, or one of the declaration keywords. T-SQL
# writes `AS` then statements, and a statement is not that shape: the first
# word of every T-SQL statement that could pass for `name type;` is listed.
_SQL_PLSQL_NOT_A_NAME = (
    rb"SELECT|EXEC|EXECUTE|SET|PRINT|UPDATE|INSERT|DELETE|IF|WHILE|RETURN|USE"
    rb"|TRUNCATE|DROP|CREATE|ALTER|WITH|MERGE|DECLARE|GOTO|THROW|COMMIT|ROLLBACK"
    rb"|FETCH|OPEN|CLOSE|DEALLOCATE|WAITFOR|RAISERROR|GRANT|REVOKE|BEGIN|END|SAVE"
    rb"|KILL|CHECKPOINT|DBCC"
)
_SQL_PLSQL_DECLARATION_RE = re.compile(
    rb"\s*(?:(?:CURSOR|TYPE|SUBTYPE|PRAGMA|PROCEDURE|FUNCTION)\b"
    rb"|(?!(?:" + _SQL_PLSQL_NOT_A_NAME + rb")\b)[A-Za-z_]\w*\s+(?:CONSTANT\s+)?"
    rb"[A-Za-z_][\w.%$#]*(?:\s*\([^()]*\))?\s*(?::=|;|DEFAULT\b|NOT\s+NULL\b))",
    re.IGNORECASE,
)
# Inside a declaration section only these matter: a BEGIN opens the body, a
# PROCEDURE / FUNCTION opens a local subprogram that has a body of its own.
_SQL_PLSQL_TOKEN_RE = re.compile(
    rb"(?P<open>\()|(?P<close>\))"
    rb"|\b(?P<begin>BEGIN)\b"
    rb"(?!\s+(?:TRAN|TRANSACTION|WORK|DISTRIBUTED|DIALOG|CONVERSATION)\b)"
    rb"|\b(?P<sub>PROCEDURE|FUNCTION)\b",
    re.IGNORECASE,
)
_SQL_PLSQL_SUB_TOKEN_RE = re.compile(
    rb"(?P<open>\()|(?P<close>\))|\b(?P<kw>IS|AS)\b|(?P<semi>;)", re.IGNORECASE
)
_SQL_PLSQL_EXTERNAL_RE = re.compile(rb"\s*(?:LANGUAGE|EXTERNAL)\b", re.IGNORECASE)
_SQL_PLSQL_MAX_NESTING = 8
_SQL_BANNER_RULE_RE = re.compile(r"^[=\-*_\s]*$")

_SQL_SIGNATURE_SCAN_LIMIT = 2000
_SQL_SIGNATURE_MAX_CHARS = 200


def _sql_leading_comment(src: bytes, offset: int) -> str:
    line_start = src.rfind(b"\n", 0, offset) + 1
    if src[line_start:offset].strip():
        return ""
    collected: list[str] = []
    end = line_start - 1
    while end >= 0:
        parse_budget.checkpoint()
        prev_start = src.rfind(b"\n", 0, end) + 1
        stripped = src[prev_start:end].strip()
        if not stripped.startswith(b"--"):
            break
        end = prev_start - 1
        text = stripped.lstrip(b"-").decode("utf-8", errors="replace").strip()
        if _SQL_BANNER_RULE_RE.match(text):
            continue
        collected.append(text)
    collected.reverse()
    return "\n".join(collected)


_SQL_CREATE_TABLE_RE = re.compile(rb"\bCREATE\s+TABLE\b", re.IGNORECASE)


def _next_permanent_table(
    source_bytes: bytes, masked: bytes, lo: int, hi: int
) -> Optional[int]:
    """Offset of the next NON-TEMP ``CREATE TABLE`` in ``[lo, hi)``, if any.

    A routine body legitimately contains ``CREATE TABLE #Temp``, often at
    column 0, so CREATE TABLE cannot be a routine boundary outright.  A table that is NOT temp is a
    different matter: nothing declares a permanent table inside a trigger or a
    procedure body in any corpus here.

    ⚠ This is what a dialect with no batch separator depends on.  DB2's sakila
    schema is one long ``;``-terminated batch alternating triggers and tables,
    so without this every trigger's range ran to the NEXT trigger and swallowed
    the tables between them: 1 table of 16.

    ⚠ Temp-ness is read from the RAW bytes at the match offset, the same way
    ``_SQL_TEMP_MARKER_RE`` is used elsewhere, because the ``#`` never survives
    into an extracted name.
    """
    for m in _SQL_CREATE_TABLE_RE.finditer(masked, lo, hi):
        parse_budget.checkpoint()
        if not _SQL_TEMP_MARKER_RE.match(source_bytes, m.start()):
            return m.start()
    return None


def _sql_active_delimiter(
    delimiters: list[tuple[int, bytes]], offset: int
) -> bytes:
    """MySQL client `DELIMITER x` in force at `offset`; `;` when none is."""
    idx = bisect.bisect_right(delimiters, offset, key=lambda d: d[0]) - 1
    return delimiters[idx][1] if idx >= 0 else b";"


def _sql_block_end(masked: bytes, begin_end: int, limit: int) -> Optional[int]:
    """End of the `BEGIN ... END;` whose BEGIN ends at `begin_end`."""
    depth = 1
    for tok in _SQL_BLOCK_TOKEN_RE.finditer(masked, begin_end, limit):
        parse_budget.checkpoint()
        if tok.lastgroup == "open":
            depth += 1
            continue
        depth -= 1
        if depth == 0:
            tail = _SQL_BLOCK_END_TAIL_RE.match(masked, tok.end(), limit)
            return tail.end() if tail else None
    return None


def _sql_dollar_end(masked: bytes, tag: re.Match[bytes], limit: int) -> Optional[int]:
    """End of the statement whose body is quoted by the `$tag$` just read."""
    close = masked.find(tag.group(), tag.end(), limit)
    if close < 0:
        return None
    after = close + len(tag.group())
    semi = masked.find(b";", after, min(limit, after + _SQL_DOLLAR_TAIL_LIMIT))
    if semi >= 0 and not _SQL_NOT_A_TAIL_RE.search(masked, after, semi):
        return semi + 1
    return after


def _sql_plsql_subprogram_end(
    masked: bytes, after_kw: int, limit: int, nesting: int
) -> Optional[int]:
    """End of a local PROCEDURE / FUNCTION whose keyword ends at `after_kw`."""
    depth = 0
    cur = after_kw
    while True:
        parse_budget.checkpoint()
        tok = _SQL_PLSQL_SUB_TOKEN_RE.search(masked, cur, limit)
        if tok is None:
            return None
        group = tok.lastgroup
        cur = tok.end()
        if group == "open":
            depth += 1
        elif group == "close":
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif group == "semi":
            return cur  # a forward declaration
        elif _SQL_PLSQL_EXTERNAL_RE.match(masked, cur, limit):
            semi = masked.find(b";", cur, limit)
            return semi + 1 if semi >= 0 else None
        else:
            return _sql_plsql_end(masked, cur, limit, nesting)


def _sql_plsql_end(
    masked: bytes, body_from: int, limit: int, nesting: int = 0
) -> Optional[int]:
    """End of a PL/SQL block whose `IS` / `AS` / `DECLARE` ends at `body_from`.

    The declaration section is skipped (its `;`-terminated declarations,
    cursors, types and pragmas hold no BEGIN, and a local subprogram is skipped
    whole through its own END), then the first BEGIN opens the body and its
    matching `END [name];` ends the block. None when that cannot be told.
    """
    if nesting > _SQL_PLSQL_MAX_NESTING:
        return None
    depth = 0
    cur = body_from
    while True:
        parse_budget.checkpoint()
        tok = _SQL_PLSQL_TOKEN_RE.search(masked, cur, limit)
        if tok is None:
            return None
        group = tok.lastgroup
        cur = tok.end()
        if group == "open":
            depth += 1
        elif group == "close":
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif group == "begin":
            return _sql_block_end(masked, cur, limit)
        else:
            sub_end = _sql_plsql_subprogram_end(masked, cur, limit, nesting + 1)
            if sub_end is None:
                return None
            cur = sub_end


def _sql_routine_terminator(
    masked: bytes,
    source_bytes: bytes,
    start: int,
    body_from: int,
    limit: int,
    delimiters: list[tuple[int, bytes]],
) -> Optional[int]:
    """Where the routine's own text ends, or None when it cannot be told.

    Every scan stays inside `[body_from, limit)`, the span the routine already
    had (next header or batch separator), so a failure to find a terminator
    falls back to exactly that and the work is linear in the file. T-SQL and
    Sybase have no reliable terminator (`AS` then statements to `GO`), so a
    body those dialects write returns None.
    """
    delimiter = _sql_active_delimiter(delimiters, start)
    if delimiter != b";":
        at = masked.find(delimiter, body_from, limit)
        return at + len(delimiter) if at >= 0 else None

    depth = 0
    last_decl: Optional[re.Match[bytes]] = None
    for tok in _SQL_HEADER_TOKEN_RE.finditer(masked, body_from, limit):
        parse_budget.checkpoint()
        group = tok.lastgroup
        if group == "open":
            depth += 1
        elif group == "close":
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif group == "dollar":
            return _sql_dollar_end(masked, tok, limit)
        elif group == "begin":
            return _sql_block_end(masked, tok.end(), limit)
        elif group == "decl":
            # An Oracle declaration section: `IS` before anything else is
            # PL/SQL (T-SQL never writes it in a header); `AS` / `DECLARE`
            # count only when what follows is shaped like a declaration.
            word = tok.group().upper()
            if (word == b"IS" and last_decl is None) or (
                word != b"IS" and _SQL_PLSQL_DECLARATION_RE.match(masked, tok.end(), limit)
            ):
                return _sql_plsql_end(masked, tok.end(), limit)
            last_decl = tok
        elif group == "semi":
            if last_decl is None:
                return tok.end()
            # `AS 'body'` is a string body; `AS` / `IS` / `DECLARE` then
            # statements is T-SQL or a PL/SQL declare section.
            if last_decl.group().upper() == b"AS" and _SQL_STRING_BODY_RE.match(
                source_bytes, last_decl.end()
            ):
                return tok.end()
            return None
    return None


def _scan_sql_routines(
    source_bytes: bytes,
    filename: str,
    table_ids: Optional[dict[str, str]] = None,
    masked: Optional[bytes] = None,
) -> list[Symbol]:
    """Trigger parent: same-file table id only. ``masked``: reuse the caller's."""
    if not _SQL_ROUTINE_HEADER_RE.search(source_bytes):
        return []

    if masked is None:
        masked = _mask_sql_noise(source_bytes)
    headers = [
        (m.start(), m.group("verb").upper(), m.group("kw").upper(), m.end())
        for m in _SQL_ROUTINE_HEADER_RE.finditer(masked)
    ]
    if not headers:
        return []

    # Keep quoted defaults in signatures.
    uncommented = _mask_sql_noise(source_bytes, mask_strings=False)

    # latin-1: one char per byte.
    line_of = _line_numbers(source_bytes.decode("latin-1"))

    delimiters = [
        (m.start(), m.group(1)) for m in _SQL_DELIMITER_LINE_RE.finditer(masked)
    ]

    symbols: list[Symbol] = []
    for idx, (start, verb, keyword, after_kw) in enumerate(headers):
        parse_budget.checkpoint()
        # Original bytes: mask blanks quoted names.
        name_match = _SQL_OBJECT_NAME_RE.match(source_bytes, after_kw - 1)
        if not name_match:
            continue
        name = _clean_sql_name(name_match.group(1).decode("utf-8", errors="replace"))
        if not name:
            continue

        kind = {b"TRIGGER": "trigger", b"FUNCTION": "function"}.get(
            keyword, "procedure"
        )
        parent = None
        if keyword == b"TRIGGER":
            on_match = _SQL_TRIGGER_ON_RE.match(masked, name_match.end())
            if on_match:
                table_match = _SQL_OBJECT_NAME_RE.match(source_bytes, on_match.end())
                if table_match and table_ids:
                    parent = table_ids.get(
                        _clean_sql_name(
                            table_match.group(1).decode("utf-8", errors="replace")
                        )
                    )

        # A routine ends at the next batch separator, the next routine header,
        # the next statement that cannot legally be nested in a body, or end of
        # file -- whichever comes first.
        #
        # ⚠ The non-nestable check is what stops a GO-less script from running
        # the last routine to EOF: everything after it was being swallowed into
        # that routine's byte range and re-parented as its child.
        end = headers[idx + 1][0] if idx + 1 < len(headers) else len(source_bytes)
        boundary = _SQL_NON_NESTABLE_CREATE_RE.search(masked, after_kw, end)
        if boundary:
            end = boundary.start()
        sep = _SQL_BATCH_SEPARATOR_RE.search(masked, start, end)
        if sep:
            end = sep.start()

        # ALTER without a body is maintenance.
        if verb == b"ALTER":
            lo = name_match.end()
            num = _SQL_PROC_NUMBER_RE.match(masked, lo, end)
            if num:
                lo = num.end()
            as_at = _SQL_BODY_START_RE.search(masked, lo, end)
            if not as_at or masked.find(b";", lo, as_at.start()) != -1:
                continue

        # The routine ends at its own terminator when its dialect has one;
        # everything else keeps running to `GO` or the next header.
        body_from = name_match.end()
        number = _SQL_PROC_NUMBER_RE.match(masked, body_from, end)
        if number:
            body_from = number.end()
        terminated = _sql_routine_terminator(
            masked, source_bytes, start, body_from, end, delimiters
        )
        if terminated is not None:
            end = terminated

        scan_end = min(end, start + _SQL_SIGNATURE_SCAN_LIMIT)
        body_as = _SQL_BODY_START_RE.search(masked, name_match.end(), scan_end)
        header_end = body_as.start() if body_as else scan_end
        signature = " ".join(
            uncommented[start:header_end].decode("utf-8", errors="replace").split()
        )
        if len(signature) > _SQL_SIGNATURE_MAX_CHARS:
            signature = signature[:_SQL_SIGNATURE_MAX_CHARS].rstrip() + "..."

        body = source_bytes[start:end]
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, kind),
            file=filename,
            name=name,
            qualified_name=name,
            kind=kind,
            language="sql",
            signature=signature,
            docstring=_sql_leading_comment(source_bytes, start),
            parent=parent,
            line=line_of(start),
            end_line=line_of(max(start, end - 1)),
            byte_offset=start,
            byte_length=len(body),
            content_hash=compute_content_hash(body),
        ))

    return symbols


_SQL_ALTER_TABLE_RE = re.compile(rb"\bALTER\s+TABLE\s", re.IGNORECASE)
# WITH CHECK / WITH NOCHECK sit between the table name and ADD in SSMS output.
_SQL_CONSTRAINT_RE = re.compile(
    rb"\bCONSTRAINT\s+(" + _SQL_IDENT_PART + rb")\s*"
    rb"(PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK|DEFAULT)\b",
    re.IGNORECASE,
)
# An UNNAMED foreign key still states the one thing a foreign key exists to
# state -- that these two tables are related -- so it is recovered too, under a
# name derived from both ends.  Chinook's SQLite and SQLAlchemy-generated DDL
# both emit FKs this way, and a nameless edge is not a missing edge.
_SQL_ANON_FK_RE = re.compile(
    rb"\bFOREIGN\s+KEY\s*\([^)]*\)\s*REFERENCES\s+(" + _SQL_IDENT_PART + rb")",
    re.IGNORECASE,
)
_SQL_CONSTRAINT_TYPE_LABELS = {
    b"PRIMARYKEY": "PRIMARY KEY",
    b"FOREIGNKEY": "FOREIGN KEY",
    b"UNIQUE": "UNIQUE",
    b"CHECK": "CHECK",
    b"DEFAULT": "DEFAULT",
}


# Sybase ASE keeps a RULE and a DEFAULT as FREE-STANDING schema objects, bound
# to columns afterwards with sp_bindrule / sp_bindefault.  A rule is a reusable
# CHECK and a default is a reusable DEFAULT, so both are `constraint` -- naming
# them anything else would need a kind whose only members are these two.
_SQL_SYBASE_RULE_DEFAULT_RE = re.compile(
    rb"\bCREATE\s+(RULE|DEFAULT)\s+(" + _SQL_IDENT_PART
    + rb"(?:\s*\.\s*" + _SQL_IDENT_PART + rb")*)",
    re.IGNORECASE,
)
# `EXEC sp_addtype 'name', ...` is how a user-defined datatype is DECLARED in
# Sybase -- there is no CREATE TYPE.  Those names are then used as column types
# across the schema, so "where is u_currency defined" is a real question that
# had no answer.
_SQL_ADDTYPE_KEYWORD_RE = re.compile(rb"\bsp_addtype\b", re.IGNORECASE)
_SQL_ADDTYPE_ARG_RE = re.compile(
    rb"\s*\(?\s*(?:@typename\s*=\s*)?(?:N?'([^']*)'|\"([^\"]*)\"|(\w+))",
    re.IGNORECASE,
)


def _scan_sybase_objects(
    source_bytes: bytes,
    filename: str,
    masked: bytes,
    line_of: Callable[[int], int],
) -> list[Symbol]:
    """Recover Sybase objects that have no CREATE the grammar understands."""
    symbols: list[Symbol] = []
    emitted: set[str] = set()

    def _emit(name: str, kind: str, sig: str, start: int, stop: int) -> None:
        if not name:
            return
        sym_id = make_symbol_id(filename, name, kind)
        if sym_id in emitted:
            return
        emitted.add(sym_id)
        body = source_bytes[start:stop]
        symbols.append(Symbol(
            id=sym_id, file=filename, name=name, qualified_name=name, kind=kind,
            language="sql", signature=sig, docstring="",
            line=line_of(start),
            end_line=line_of(stop),
            byte_offset=start, byte_length=len(body),
            content_hash=compute_content_hash(body),
        ))

    for m in _SQL_SYBASE_RULE_DEFAULT_RE.finditer(masked):
        parse_budget.checkpoint()
        keyword = m.group(1).upper().decode()
        name = _clean_sql_name(
            source_bytes[m.start(2):m.end(2)].decode("utf-8", errors="replace")
        )
        _emit(name, "constraint", f"CREATE {keyword} {name}", m.start(), m.end())

    for m in _SQL_ADDTYPE_KEYWORD_RE.finditer(masked):
        parse_budget.checkpoint()
        # ⚠ Keyword found in the MASK (so a commented-out call is not a type),
        # argument read from the ORIGINAL bytes -- sp_addtype's arguments are
        # single-quoted and the mask blanks single-quoted strings, so matching
        # the whole call against the mask finds a name that is all spaces.
        arg = _SQL_ADDTYPE_ARG_RE.match(source_bytes, m.end())
        if not arg:
            continue
        raw = next(
            (arg.group(g) for g in (1, 2, 3) if arg.group(g) is not None), b""
        )
        name = _clean_sql_name(raw.decode("utf-8", errors="replace"))
        _emit(name, "type", f"sp_addtype {name}", m.start(), arg.end())

    return symbols


def _scan_sql_constraints(
    source_bytes: bytes,
    filename: str,
    masked: bytes,
    table_ranges: list[tuple[int, int, str]],
    line_of: Callable[[int], int],
    table_ids: Optional[dict[str, str]] = None,
) -> list[Symbol]:
    """Recover named constraints -- PK, FK, UNIQUE, CHECK, DEFAULT.

    ``ALTER TABLE ... ADD CONSTRAINT`` produced NOTHING at any file layout
    before this existed, in the grammar path or the scan: measured, all three of
    PRIMARY KEY / FOREIGN KEY / DEFAULT returned an empty symbol list even when
    they were the only statement in the file.  That made a foreign key -- the one
    piece of DDL that states a relationship BETWEEN two tables -- unsearchable.

    Both spellings are recovered from one pattern:

    - ``ALTER TABLE T ADD CONSTRAINT c ...`` -- parent read from the ALTER header.
    - ``CREATE TABLE T ( ..., CONSTRAINT c PRIMARY KEY (...) )`` -- parent read
      from the enclosing table's byte range, which the grammar already resolved.

    ⚠ Keywords are located in ``masked`` and names are read from the ORIGINAL
    bytes, the same split ``_scan_sql_routines`` uses: a commented-out or quoted
    constraint is not a constraint, but a bracket-quoted name must survive.

    ``parent`` is the constrained table's symbol id when that table is defined
    in the same file, else None -- the rule triggers follow -- and the table is
    always named in the signature.

    ⚠ Every lookup below is a bisect over a list built once, so the scan stays
    linear in the file however many constraints and tables it holds.
    """
    if not _SQL_CONSTRAINT_RE.search(masked):
        return []

    alter_starts: list[int] = []
    alter_ends: list[int] = []
    for m in _SQL_ALTER_TABLE_RE.finditer(masked):
        parse_budget.checkpoint()
        alter_starts.append(m.start())
        alter_ends.append(m.end())

    tables = sorted(table_ranges)
    table_starts = [lo for lo, _hi, _nm in tables]
    separators = [m.start() for m in _SQL_BATCH_SEPARATOR_RE.finditer(masked)]

    # (start, stop, name, type-label) for both spellings, in file order.
    found: list[tuple[int, int, str, str]] = []
    named_spans: list[tuple[int, int]] = []
    for m in _SQL_CONSTRAINT_RE.finditer(masked):
        parse_budget.checkpoint()
        named_spans.append((m.start(), m.end()))
        found.append((
            m.start(),
            m.end(),
            # Read from the original: the mask fills a bracketed name with `_`.
            _clean_sql_name(
                source_bytes[m.start(1):m.end(1)].decode("utf-8", errors="replace")
            ),
            _SQL_CONSTRAINT_TYPE_LABELS.get(
                b"".join(m.group(2).upper().split()), "CONSTRAINT"
            ),
        ))
    named_starts = [lo for lo, _hi in named_spans]
    for m in _SQL_ANON_FK_RE.finditer(masked):
        parse_budget.checkpoint()
        k = bisect.bisect_right(named_starts, m.start()) - 1
        if k >= 0 and m.start() < named_spans[k][1]:
            continue  # already covered by its CONSTRAINT <name> prefix
        target = _clean_sql_name(
            source_bytes[m.start(1):m.end(1)].decode("utf-8", errors="replace")
        )
        found.append((m.start(), m.end(), "", f"FOREIGN KEY REFERENCES {target}"))
    found.sort()

    symbols: list[Symbol] = []
    emitted_ids: set[str] = set()
    for start, stop, name, ctype in found:
        parse_budget.checkpoint()

        # Parent: the nearest ALTER TABLE before it, else the table whose byte
        # range contains it.  An ALTER wins because a CREATE TABLE body cannot
        # contain an ALTER, so the nearer statement is always the right one.
        parent = None
        k = bisect.bisect_left(alter_starts, start) - 1
        if k >= 0:
            tbl = _SQL_OBJECT_NAME_RE.match(source_bytes, alter_ends[k] - 1)
            if tbl:
                parent = _clean_sql_name(
                    tbl.group(1).decode("utf-8", errors="replace")
                ) or None
        t = bisect.bisect_right(table_starts, start) - 1
        if parent is None and t >= 0 and start < tables[t][1]:
            parent = tables[t][2]
        t = bisect.bisect_left(table_starts, start) - 1
        if parent is None and t >= 0:
            # The table's byte range can END EARLY when the grammar trips over
            # something in the column list -- a Sybase MATERIALIZED computed
            # column does exactly that -- leaving an inline constraint sitting
            # just past its own table.  Fall back to the nearest table opened
            # before it, but ONLY when no batch separator intervenes: same
            # batch means same statement, and that is what makes this safe
            # rather than a guess.
            lo = tables[t][0]
            s = bisect.bisect_left(separators, lo)
            if s == len(separators) or separators[s] >= start:
                parent = tables[t][2]

        if not name:
            # Unnamed FK: derive one from both ends so it is addressable at all.
            target = ctype.rsplit(" ", 1)[-1]
            name = f"FK_{(parent or 'table').split('.')[-1]}_{target.split('.')[-1]}"
            ctype = "FOREIGN KEY"

        symbol_id = make_symbol_id(filename, name, "constraint")
        if symbol_id in emitted_ids:
            continue
        emitted_ids.add(symbol_id)

        body = source_bytes[start:stop]
        on_target = f" ON {parent}" if parent else ""
        parent = (table_ids or {}).get(parent) if parent else None
        symbols.append(Symbol(
            id=symbol_id,
            file=filename,
            name=name,
            qualified_name=name,
            kind="constraint",
            language="sql",
            signature=f"CONSTRAINT {name} {ctype}{on_target}",
            docstring="",
            parent=parent,
            line=line_of(start),
            end_line=line_of(stop),
            byte_offset=start,
            byte_length=len(body),
            content_hash=compute_content_hash(body),
        ))

    return symbols


# Grammar drops '#'; read raw bytes.
_SQL_TEMP_MARKER_RE = re.compile(
    rb"\bCREATE\s+(?:GLOBAL\s+|LOCAL\s+)?"
    rb"(?:TEMP(?:ORARY)?\s+TABLE\b"
    rb"|TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[#@])",
    re.IGNORECASE,
)

_SQL_LOCAL_ONLY_KINDS: frozenset[str] = frozenset({"table"})


def _resolve_nested_sql_symbols(
    symbols: list[Symbol],
    routines: list[Symbol],
    source_bytes: bytes,
) -> list[Symbol]:
    """Containment, not ERROR ancestry, marks nesting."""
    if not routines or not symbols:
        return symbols

    # Routines sorted, disjoint: bisect suffices.
    starts = [r.byte_offset for r in routines]

    resolved: list[Symbol] = []
    for sym in symbols:
        parse_budget.checkpoint()
        idx = bisect.bisect_right(starts, sym.byte_offset) - 1
        host = None
        if idx >= 0:
            routine = routines[idx]
            if routine.byte_offset < sym.byte_offset < routine.byte_offset + routine.byte_length:
                host = routine.id
        if host is None:
            resolved.append(sym)
            continue

        if sym.kind in _SQL_LOCAL_ONLY_KINDS and _SQL_TEMP_MARKER_RE.match(
            source_bytes, sym.byte_offset
        ):
            continue

        resolved.append(replace(sym, parent=host))

    return resolved


def _parse_sql_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from SQL source files using tree-sitter.

    The derekstride/tree-sitter-sql grammar exposes these top-level node types
    (inside ``program → statement``):

    - ``create_table``    — table DDL.  Name in ``object_reference → identifier``.
    - ``create_view``     — view DDL.   Name in ``object_reference → identifier``.
    - ``create_function`` — UDF/stored function.  Name in ``object_reference``.
                            Parameters in ``function_arguments``.
    - ``create_index``    — index DDL.  Name is a direct ``identifier`` child.
    - ``create_schema``   — schema DDL. Name is a direct ``identifier`` child.
    - ``cte``             — CTE definition inside a WITH clause.  Name is a
                            direct ``identifier`` child.

    ``CREATE PROCEDURE`` and ``CREATE TRIGGER`` produce ERROR nodes in this
    grammar; ``_scan_sql_routines`` recovers them.

    Jinja-templated SQL (dbt models) is pre-processed by ``sql_preprocessor``
    to replace ``{{ }}``, ``{% %}``, and ``{# #}`` tokens with ``__jinja__``
    before parsing.  dbt directives (``{% macro %}``, ``{% test %}``,
    ``{% snapshot %}``, ``{% materialization %}``) are extracted as symbols
    before stripping.
    """
    from .grammar_pack import get_parser as _get_parser
    from .sql_preprocessor import strip_jinja, is_jinja_sql, extract_dbt_directives

    # Extract dbt directives before stripping Jinja (macro, test, snapshot, etc.)
    dbt_symbols: list[Symbol] = []
    has_jinja = is_jinja_sql(source_bytes)
    if has_jinja:
        dbt_directives = extract_dbt_directives(source_bytes)
        for d in dbt_directives:
            # Map directive type to symbol kind
            parse_budget.checkpoint()
            if d.directive in ("macro", "test", "materialization"):
                kind = "function"
            else:  # snapshot
                kind = "type"

            # Build a readable signature
            if d.params:
                sig = f"{{% {d.directive} {d.name}({d.params}) %}}"
            else:
                sig = f"{{% {d.directive} {d.name} %}}"

            c_hash = compute_content_hash(
                source_bytes[d.byte_offset:d.byte_offset + d.byte_length]
            )

            dbt_symbols.append(Symbol(
                id=make_symbol_id(filename, d.name, kind),
                file=filename,
                name=d.name,
                qualified_name=d.name,
                kind=kind,
                language="sql",
                signature=sig,
                docstring=d.docstring,
                line=d.line,
                end_line=d.end_line,
                byte_offset=d.byte_offset,
                byte_length=d.byte_length,
                content_hash=c_hash,
            ))

        source_bytes = strip_jinja(source_bytes)

    # One mask serves three consumers: the GO rewrite below, the routine scan,
    # and the constraint scan.  It is the expensive step, so it is built once.
    masked = _mask_sql_noise(source_bytes)

    try:
        parser = _get_parser("sql")
        batches = _sql_batch_spans(masked, len(source_bytes))
    except Exception:
        return []

    symbols: list[Symbol] = []

    # The walk below reads node text out of whichever batch is being parsed and
    # stamps WHOLE-FILE coordinates onto the symbols it builds.  Cells rather
    # than parameters because the readers are closures shared by every batch.
    _active: list[bytes] = [source_bytes]
    _base = [0, 0]  # byte offset, 0-based line offset of the active batch

    # Node types we extract and their symbol kind
    NODE_KIND_MAP = {
        "create_table": "table",
        "create_view": "view",
        "create_function": "function",
        "create_index": "index",
        "create_schema": "type",
        "cte": "function",
    }

    def _node_text(node) -> str:
        return _active[0][node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _extract_name(node) -> str | None:
        """Extract the name from a SQL DDL node."""
        node_type = node.type

        # create_table, create_view, create_function: name in object_reference child
        if node_type in ("create_table", "create_view", "create_function"):
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "object_reference":
                    # object_reference may contain schema.name (multiple identifiers)
                    # Take the full text as the name (e.g. "schema.table_name")
                    return _clean_sql_name(_node_text(child)) or None
            return None

        # create_index, create_schema, cte: name is a direct identifier child
        if node_type in ("create_index", "create_schema", "cte"):
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "identifier":
                    return _clean_sql_name(_node_text(child)) or None
            return None

        return None

    def _build_signature(node) -> str:
        """Build a concise signature for a SQL symbol."""
        node_type = node.type

        if node_type == "create_function":
            name = _extract_name(node) or "?"
            # Look for function_arguments and return type
            args_text = ""
            return_text = ""
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "function_arguments":
                    args_text = _node_text(child)
                elif child.type == "keyword_returns":
                    # Return type is the next sibling after RETURNS keyword
                    idx = node.children.index(child)
                    if idx + 1 < len(node.children):
                        return_text = f" RETURNS {_node_text(node.children[idx + 1])}"
            return f"CREATE FUNCTION {name}{args_text}{return_text}"

        if node_type == "create_table":
            name = _extract_name(node) or "?"
            # Include column list summary
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "column_definitions":
                    cols = [_node_text(c).split()[0] for c in child.children
                            if c.type == "column_definition"]
                    if cols:
                        return f"CREATE TABLE {name} ({', '.join(cols)})"
            return f"CREATE TABLE {name}"

        if node_type == "create_view":
            name = _extract_name(node) or "?"
            return f"CREATE VIEW {name}"

        if node_type == "create_index":
            name = _extract_name(node) or "?"
            # Find the ON target; skip ERROR nodes.
            on_target = ""
            for i, child in enumerate(node.children):
                parse_budget.checkpoint()
                if child.type != "keyword_on":
                    continue
                for following in node.children[i + 1:]:
                    parse_budget.checkpoint()
                    if following.type in ("object_reference", "identifier"):
                        on_target = f" ON {_clean_sql_name(_node_text(following))}"
                        break
                break
            return f"CREATE INDEX {name}{on_target}"

        if node_type == "create_schema":
            name = _extract_name(node) or "?"
            return f"CREATE SCHEMA {name}"

        if node_type == "cte":
            name = _extract_name(node) or "?"
            return f"WITH {name} AS (...)"

        return _node_text(node)[:120]

    def _collect_docstring(node) -> str:
        """Collect preceding -- or /* */ comment siblings as a docstring."""
        lines: list[str] = []
        prev = node.prev_named_sibling
        while prev and prev.type in ("comment", "marginalia"):
            parse_budget.checkpoint()
            raw = _node_text(prev).lstrip("-").lstrip("/").lstrip("*").strip()
            lines.insert(0, raw)
            prev = prev.prev_named_sibling
        return "\n".join(lines) if lines else ""

    # A batch may be walked twice (see the loop below).  Coordinates, not ids,
    # decide whether a hit is the same object: the ordinal rule would happily
    # number the SECOND sighting of one table `~2`.
    seen_coords: set[tuple[str, str, int]] = set()

    def _walk(node) -> None:
        """Recursively walk the AST to find extractable nodes."""
        if node.type in NODE_KIND_MAP:
            name = _extract_name(node)
            kind = NODE_KIND_MAP[node.type]
            coord = (kind, name or "", node.start_point[0] + 1 + _base[1])
            if name and coord not in seen_coords:
                seen_coords.add(coord)
                signature = _build_signature(node)

                # Collect docstring from preceding comment sibling
                # For nodes inside statement wrappers, check the statement's sibling
                doc_node = node
                if node.parent and node.parent.type == "statement":
                    doc_node = node.parent
                docstring = _collect_docstring(doc_node)

                c_hash = compute_content_hash(
                    _active[0][node.start_byte:node.end_byte]
                )

                line_no = node.start_point[0] + 1 + _base[1]
                sym = Symbol(
                    id=make_symbol_id(filename, name, kind),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind=kind,
                    language="sql",
                    signature=signature,
                    docstring=docstring,
                    line=line_no,
                    end_line=node.end_point[0] + 1 + _base[1],
                    byte_offset=node.start_byte + _base[0],
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=c_hash,
                )
                symbols.append(sym)

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    # Scanned up front because the grammar loop needs the ranges: a routine body
    # is exactly the thing the grammar cannot parse, and knowing where one sits
    # is what lets the second pass below step over it.
    scanned_routines = _scan_sql_routines(source_bytes, filename, masked=masked)

    # ⚠⚠ The range a routine is BLANKED over is NOT the routine's extent, and
    # conflating them broke a standing contract: a permanent table declared
    # inside a deploy procedure is real, and is re-parented onto that procedure
    # rather than dropped (see test_real_table_inside_routine_is_reparented).
    # That re-parenting needs the FULL extent, so the extent stays permissive.
    # Blanking wants the opposite -- it must stop before any permanent table, or
    # a dialect with no batch separator blanks its own tables away. Two
    # purposes, two ranges.
    routine_ranges = []
    for r in scanned_routines:
        parse_budget.checkpoint()
        rlo = r.byte_offset
        rhi = rlo + r.byte_length
        perm = _next_permanent_table(source_bytes, masked, rlo, rhi)
        routine_ranges.append((rlo, perm if perm is not None else rhi))

    # latin-1: one char per byte.
    line_of = _line_numbers(source_bytes.decode("latin-1"))
    # Routines are disjoint and in file order, as are batches, so one cursor
    # finds every routine a batch overlaps without rescanning the list.
    next_routine = 0
    for _lo, _hi in batches:
        parse_budget.checkpoint()
        chunk = source_bytes[_lo:_hi]
        if not chunk.strip():
            continue
        # ⚠ Both rewrites run PER BATCH, and that is not a tidy-up.
        # `_neutralize_sql_alter_statements` blanks from ALTER TABLE to the next
        # `;`, and with no batch boundary to stop it, it blanked the entire rest
        # of the file.  Measured when it was hoisted out of this loop: sakila's
        # SQL Server schema fell from 84 symbols to 46, losing 14 of 15 tables
        # and all 24 indexes.  A batch is the unit that bounds it.
        chunk_masked = masked[_lo:_hi]
        chunk = _neutralize_sql_alter_statements(chunk, chunk_masked)
        chunk = _neutralize_sql_conditional_guards(chunk, chunk_masked)
        chunk = _neutralize_sql_bracket_identifiers(chunk, chunk_masked)
        chunk = _neutralize_sql_check_constraints(chunk, chunk_masked)
        _active[0] = chunk
        _base[0] = _lo
        _base[1] = line_of(_lo) - 1
        try:
            _walk(parser.parse(chunk).root_node)
        except Exception:
            logger.debug(
                "sql: batch at byte %d of %s failed to parse", _lo, filename,
                exc_info=True,
            )

        # ⚠⚠ Second pass, with this batch's routine bodies blanked out.  It is a
        # UNION with the first pass, never a replacement, and that is the whole
        # design: blanking ALONE was measured and trades losses -- DB2's sakila
        # goes 1 table to 16, but PostgreSQL's loses one -- so neither pass is
        # right on its own.  Running both and keeping everything either finds
        # costs one extra parse of the batches that contain a routine.
        #
        # Blanking throws nothing away: a routine body is exactly what the scan
        # above already owns, and what the grammar turns into an ERROR node that
        # swallows every statement after it.  DB2 needs this and cannot use
        # batch isolation instead -- its schema is one long `;`-terminated batch
        # alternating triggers and tables, with no separator anywhere.
        while (
            next_routine < len(routine_ranges)
            and routine_ranges[next_routine][1] <= _lo
        ):
            parse_budget.checkpoint()
            next_routine += 1
        overlapping = []
        k = next_routine
        while k < len(routine_ranges) and routine_ranges[k][0] < _hi:
            parse_budget.checkpoint()
            rlo, rhi = routine_ranges[k]
            if rhi > _lo:
                overlapping.append((max(rlo, _lo), min(rhi, _hi)))
            k += 1
        if not overlapping:
            continue
        masked_chunk = bytearray(chunk)
        for rlo, rhi in overlapping:
            parse_budget.checkpoint()
            _sql_blank(masked_chunk, rlo - _lo, rhi - _lo)
        if not masked_chunk.strip():
            continue
        _active[0] = bytes(masked_chunk)
        try:
            _walk(parser.parse(bytes(masked_chunk)).root_node)
        except Exception:
            logger.debug(
                "sql: routine-blanked batch at byte %d of %s failed to parse",
                _lo, filename, exc_info=True,
            )
    _active[0] = source_bytes
    _base[0] = _base[1] = 0

    # Temp tables are not schema objects.
    table_ids = {
        s.name: s.id
        for s in symbols
        if s.kind == "table" and not _SQL_TEMP_MARKER_RE.match(source_bytes, s.byte_offset)
    }
    routine_symbols = _scan_sql_routines(source_bytes, filename, table_ids, masked)
    # A FUNCTION the grammar parsed wins over the scan's fallback for it: the
    # AST gives the better signature.
    seen_ids = {s.id for s in dbt_symbols} | {s.id for s in symbols}
    routine_symbols = [
        s for s in routine_symbols if s.kind != "function" or s.id not in seen_ids
    ]
    symbols = _resolve_nested_sql_symbols(symbols, routine_symbols, source_bytes)

    # Named constraints are invisible to the grammar in both spellings, so they
    # are scanned too.  The table byte ranges come from the walk above, which is
    # what lets an inline `CONSTRAINT ... PRIMARY KEY` name its own table.
    table_ranges = [
        (t.byte_offset, t.byte_offset + t.byte_length, t.qualified_name)
        for t in symbols if t.kind == "table"
    ]
    seen_ids |= {s.id for s in symbols} | {s.id for s in routine_symbols}
    constraint_symbols = [
        c for c in _scan_sql_constraints(
            source_bytes, filename, masked, table_ranges, line_of, table_ids
        )
        if c.id not in seen_ids
    ]

    sybase_symbols = [
        c for c in _scan_sybase_objects(source_bytes, filename, masked, line_of)
        if c.id not in seen_ids
    ]

    # Merge dbt directive symbols with tree-sitter SQL symbols
    all_symbols = (
        dbt_symbols + symbols + routine_symbols
        + constraint_symbols + sybase_symbols
    )
    all_symbols.sort(key=lambda s: s.line)
    return all_symbols


def _parse_objc_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Objective-C source and extract class interfaces, implementations, and methods."""
    try:
        parser = get_parser("objc")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    CLASS_NODE_TYPES = {
        "class_interface": "class",
        "class_implementation": "class",
        "category_interface": "class",
        "category_implementation": "class",
        "protocol_declaration": "type",
    }

    def _get_class_name(node) -> Optional[str]:
        """First identifier child is the class name in ObjC @interface/@implementation."""
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "identifier":
                return source[child.start_byte:child.end_byte]
        return None

    def _get_selector(node) -> Optional[str]:
        """Build an ObjC method selector from identifier and method_parameter children.

        Simple method  - (void)bar          -> "bar"
        Multi-keyword  - (void)foo:(id)x    -> "foo:"
        Multi-keyword  - (void)foo:(id)x bar:(id)y -> "foo:bar:"
        """
        identifiers: list[str] = []
        has_params = False
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "identifier":
                identifiers.append(source[child.start_byte:child.end_byte])
            elif child.type == "method_parameter":
                has_params = True
        if not identifiers:
            return None
        if has_params:
            return ":".join(identifiers) + ":"
        return identifiers[0]

    def _struct_declarations(node):
        """Every `struct_declaration` under a member node, at either depth.

        ⚠ `@property int view;` carries it directly; an ivar block wraps each
        one in an `instance_variable` first. One walk, so a grammar that later
        adds a wrapper does not silently drop the member.
        """
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "struct_declaration":
                yield child
            elif child.type == "instance_variable":
                for g in child.children:
                    parse_budget.checkpoint()
                    if g.type == "struct_declaration":
                        yield g

    #: The enclosing `@interface`/`@implementation`, as a SYMBOL rather than a
    #: name (#782). It held the name alone, so every method was qualified
    #: correctly and owned by nothing.
    current_class: list[Optional[Symbol]] = [None]

    def _walk(node) -> None:
        if node.type in CLASS_NODE_TYPES:
            name = _get_class_name(node)
            if name:
                prev_class = current_class[0]
                sym = Symbol(
                    id=make_symbol_id(filename, name, CLASS_NODE_TYPES[node.type]),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind=CLASS_NODE_TYPES[node.type],
                    language="objc",
                    signature=f"@{node.type.replace('_', ' ')} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)
                current_class[0] = sym
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child)
                current_class[0] = prev_class
                return
        elif node.type in ("instance_variables", "property_declaration") and current_class[0]:
            # #782: a class's state was never extracted. ⚠⚠ TWO grammar nodes
            # and TWO words: an ivar inside `{ }` is a `field`, and `@property`
            # is what ObjC calls a property and declares separately. Routing
            # both through one branch would be wrong in one of them -- #743's
            # split, where the CHANNEL is not the kind.
            kind = "field" if node.type == "instance_variables" else "property"
            for declaration in _struct_declarations(node):
                parse_budget.checkpoint()
                for declarator in declaration.children:
                    parse_budget.checkpoint()
                    if declarator.type != "struct_declarator":
                        continue
                    ident = next(
                        (c for c in declarator.children if c.type == "identifier"), None
                    )
                    if ident is None:
                        continue
                    name = source[ident.start_byte:ident.end_byte]
                    qualified, owner_id = _member_of(current_class[0], name)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, qualified, kind),
                        file=filename,
                        name=name,
                        qualified_name=qualified,
                        kind=kind,
                        language="objc",
                        signature=source[
                            declaration.start_byte:declaration.end_byte
                        ].split(";")[0].strip()[:120],
                        docstring="",
                        line=declaration.start_point[0] + 1,
                        end_line=declaration.end_point[0] + 1,
                        byte_offset=declaration.start_byte,
                        byte_length=declaration.end_byte - declaration.start_byte,
                        content_hash=compute_content_hash(
                            source_bytes[declaration.start_byte:declaration.end_byte]
                        ),
                        parent=owner_id,
                    ))
            return
        elif node.type in ("method_declaration", "method_definition") and current_class[0]:
            selector = _get_selector(node)
            if selector:
                qualified, owner_id = _member_of(current_class[0], selector)
                raw_sig = source[node.start_byte:node.start_byte + min(120, node.end_byte - node.start_byte)]
                sym = Symbol(
                    id=make_symbol_id(filename, qualified, "method"),
                    file=filename,
                    name=selector,
                    qualified_name=qualified,
                    kind="method",
                    language="objc",
                    signature=raw_sig.split("{")[0].strip(),
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                )
                symbols.append(sym)
                return
        elif node.type == "function_definition":
            name = None
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "function_declarator":
                    for sub in child.children:
                        parse_budget.checkpoint()
                        if sub.type == "identifier":
                            name = source[sub.start_byte:sub.end_byte]
                            break
            if name:
                raw_sig = source[node.start_byte:node.start_byte + min(120, node.end_byte - node.start_byte)]
                sym = Symbol(
                    id=make_symbol_id(filename, name, "function"),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind="function",
                    language="objc",
                    signature=raw_sig.split("{")[0].strip(),
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)
        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


def _parse_proto_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Protocol Buffer source and extract messages, services, RPCs, and enums."""
    try:
        parser = get_parser("proto")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    NODE_MAP = {
        "message": ("class", "message_name"),
        "enum": ("type", "enum_name"),
        "service": ("class", "service_name"),
        "rpc": ("method", "rpc_name"),
        "extend": ("class", "message_name"),
    }

    def _get_name(node, name_child_type: str) -> Optional[str]:
        """Find the name child node and return its text.

        Name nodes (e.g. message_name) contain a single identifier child.
        Return the full text of the name node which equals the identifier text.
        """
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == name_child_type:
                return source[child.start_byte:child.end_byte].strip()
        return None

    def _walk(node, scope: str = "") -> None:
        if node.type in NODE_MAP:
            kind, name_child_type = NODE_MAP[node.type]
            name = _get_name(node, name_child_type)
            if name:
                qualified = f"{scope}.{name}" if scope else name
                sym = Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename,
                    name=name,
                    qualified_name=qualified,
                    kind=kind,
                    language="proto",
                    signature=f"{node.type} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)
                new_scope = qualified if node.type in ("message", "service") else scope
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child, new_scope)
                return
        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


def _parse_hcl_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse HCL/Terraform source and extract named blocks as symbols.

    resource "aws_instance" "web"  -> name="aws_instance.web", kind=class
    variable "name"                -> name="name",             kind=constant
    module "vpc"                   -> name="vpc",              kind=class
    output "ip"                    -> name="ip",               kind=constant
    provider "aws"                 -> name="aws",              kind=type
    """
    try:
        parser = get_parser("hcl")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    BLOCK_KINDS = {
        "resource": "class",
        "data": "class",
        "module": "class",
        "variable": "constant",
        "output": "constant",
        "locals": "constant",
        "provider": "type",
        "terraform": "type",
    }

    def _string_lit_text(node) -> str:
        """Extract the string value from a string_lit node.

        HCL string_lit children: quoted_template_start + template_literal + quoted_template_end
        """
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "template_literal":
                return source[child.start_byte:child.end_byte].strip()
        # fallback: strip surrounding quotes from raw text
        return source[node.start_byte:node.end_byte].strip().strip('"')

    def _walk(node) -> None:
        if node.type == "block":
            block_type: Optional[str] = None
            labels: list[str] = []
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "identifier" and block_type is None:
                    block_type = source[child.start_byte:child.end_byte].strip()
                elif child.type == "string_lit" and block_type is not None:
                    label = _string_lit_text(child)
                    if label:
                        labels.append(label)
                elif child.type in ("block_start", "body"):
                    break

            if block_type and block_type in BLOCK_KINDS:
                kind = BLOCK_KINDS[block_type]
                if block_type in ("resource", "data") and len(labels) >= 2:
                    name = f"{labels[0]}.{labels[1]}"
                    signature = f'{block_type} "{labels[0]}" "{labels[1]}"'
                elif labels:
                    name = labels[0]
                    signature = f'{block_type} "{labels[0]}"'
                else:
                    name = block_type
                    signature = block_type

                sym = Symbol(
                    id=make_symbol_id(filename, name, kind),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind=kind,
                    language="hcl",
                    signature=signature,
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


def _parse_graphql_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse GraphQL schema/query files and extract type, operation, and fragment definitions."""
    try:
        parser = get_parser("graphql")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    NODE_KINDS = {
        "object_type_definition": "type",
        "interface_type_definition": "type",
        "union_type_definition": "type",
        "enum_type_definition": "type",
        "input_object_type_definition": "type",
        "scalar_type_definition": "type",
        "schema_definition": "type",
        "object_type_extension": "type",
        "interface_type_extension": "type",
        "enum_type_extension": "type",
        "input_object_type_extension": "type",
        "operation_definition": "function",
        "fragment_definition": "function",
    }

    def _get_name(node) -> Optional[str]:
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "name":
                return source[child.start_byte:child.end_byte].strip()
            if child.type == "fragment_name":
                return source[child.start_byte:child.end_byte].strip() or None
        return None

    def _walk(node) -> None:
        if node.type in NODE_KINDS:
            kind = NODE_KINDS[node.type]
            name = _get_name(node)
            if not name and node.type == "operation_definition":
                for child in node.children:
                    parse_budget.checkpoint()
                    if child.type == "operation_type":
                        name = source[child.start_byte:child.end_byte].strip()
                        break
                name = name or "anonymous"
            if not name and node.type == "schema_definition":
                name = "schema"
            if name:
                short = node.type.replace("_definition", "").replace("_extension", "").replace("_type", "")
                sym = Symbol(
                    id=make_symbol_id(filename, name, kind),
                    file=filename,
                    name=name,
                    qualified_name=name,
                    kind=kind,
                    language="graphql",
                    signature=f"{short} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)
            return  # don't recurse into definitions

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


def _parse_css_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse CSS files and extract rule sets, @keyframes, @media, and @supports as symbols.

    Extracted symbol kinds:
    - rule_set selectors  → kind "class"    (e.g. ``.container``, ``#header``, ``body``)
    - @keyframes          → kind "function" (e.g. ``@keyframes slideIn``)
    - @media / @supports  → kind "type"     (e.g. ``@media (max-width: 768px)``)
    """
    try:
        parser = get_parser("css")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _selector_name(selectors_node) -> str:
        """Return a concise, stable selector string (≤80 chars)."""
        raw = _text(selectors_node).strip()
        # Collapse internal whitespace sequences to a single space
        raw = " ".join(raw.split())
        return raw[:80] if len(raw) > 80 else raw

    def _make(name: str, kind: str, node, signature: str) -> Symbol:
        return Symbol(
            id=make_symbol_id(filename, name, kind),
            file=filename,
            name=name,
            qualified_name=name,
            kind=kind,
            language="css",
            signature=signature,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
        )

    for node in tree.root_node.children:
        parse_budget.checkpoint()
        if node.type == "rule_set":
            selectors_node = next((c for c in node.children if c.type == "selectors"), None)
            if selectors_node is None:
                continue
            name = _selector_name(selectors_node)
            if not name:
                continue
            symbols.append(_make(name, "class", node, name))

        elif node.type == "keyframes_statement":
            name_node = next((c for c in node.children if c.type == "keyframes_name"), None)
            if name_node is None:
                continue
            kf_name = _text(name_node).strip()
            if not kf_name:
                continue
            full_name = f"@keyframes {kf_name}"
            symbols.append(_make(full_name, "function", node, full_name))

        elif node.type in ("media_statement", "supports_statement"):
            # Use first line stripped of trailing '{' as the name/signature
            first_line = _text(node).split("\n")[0].strip().rstrip("{").strip()
            if len(first_line) > 80:
                first_line = first_line[:77] + "..."
            if not first_line:
                continue
            symbols.append(_make(first_line, "type", node, first_line))

    return symbols


def _parse_json_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse JSON files and extract top-level object keys as constants.

    Extracted symbol kind:
    - Top-level key in the root object → kind "constant"
      (e.g. ``"name"``, ``"dependencies"``, ``"scripts"`` in package.json)

    Arrays at the root level produce no symbols. Deeply nested keys are
    intentionally skipped — only root-level keys are extracted to avoid
    noise in large config files.
    """
    try:
        parser = get_parser("json")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    # document → object → pair*
    root = tree.root_node
    obj = next((c for c in root.children if c.type == "object"), None)
    if obj is None:
        return []

    for pair in obj.children:
        parse_budget.checkpoint()
        if pair.type != "pair":
            continue
        key_node = next((c for c in pair.children if c.type == "string"), None)
        if key_node is None:
            continue
        content_node = next((c for c in key_node.children if c.type == "string_content"), None)
        key_text = (
            source_bytes[content_node.start_byte:content_node.end_byte].decode("utf-8", errors="replace")
            if content_node is not None
            else source_bytes[key_node.start_byte:key_node.end_byte].decode("utf-8", errors="replace").strip('"')
        )
        if not key_text:
            continue
        # Build a brief signature: "key": <first-line-of-value>
        val_src = source_bytes[pair.start_byte:pair.end_byte].decode("utf-8", errors="replace")
        sig = " ".join(val_src.split())
        if len(sig) > 100:
            sig = sig[:97] + "..."
        symbols.append(Symbol(
            id=make_symbol_id(filename, key_text, "constant"),
            file=filename,
            name=key_text,
            qualified_name=key_text,
            kind="constant",
            language="json",
            signature=sig,
            line=pair.start_point[0] + 1,
            end_line=pair.end_point[0] + 1,
            byte_offset=pair.start_byte,
            byte_length=pair.end_byte - pair.start_byte,
            content_hash=compute_content_hash(source_bytes[pair.start_byte:pair.end_byte]),
        ))

    return symbols


def _parse_toml_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse TOML files and extract tables, array tables, and key-value pairs as symbols.

    Extracted symbol kinds:
    - Table ([section]) → kind "type"
    - Array table ([[section]]) → kind "class"
    - Key-value pair → kind "constant"

    TOML tables are the primary structural units, similar to sections in INI files.
    Array tables represent lists of tables. Key-value pairs at the top level
    and inside tables are extracted as constants.

    Unlike ``_parse_json_symbols``, which caps at root-level keys to avoid noise
    in large config files, this extracts every pair at every depth. That
    divergence is deliberate: TOML tables are genuinely structural, lock files
    do not route here (Cargo.lock / uv.lock / poetry.lock carry no ``.toml``
    extension), and a typical pyproject.toml yields tens of symbols, not
    thousands. ``name`` is the leaf segment and ``qualified_name`` the full
    dotted path, matching every other extractor in this module.
    """
    try:
        parser = get_parser("toml")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _extract_key_parts(node) -> list[str]:
        """Extract a TOML key node as its path segments.

        tree-sitter-toml nests ``dotted_key`` left-recursively, so
        ``[tool.ruff.lint]`` is ``dotted_key(dotted_key(tool, ruff), lint)``.
        Recursing on the nested node is what keeps every segment; matching only
        the leaf types drops all but the last one.
        """
        if node.type == "bare_key":
            return [source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")]
        elif node.type == "quoted_key":
            content = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
            return [content.strip('"').strip("'")]
        elif node.type == "dotted_key":
            parts: list[str] = []
            for child in node.children:
                parse_budget.checkpoint()
                if child.type in ("bare_key", "quoted_key", "dotted_key"):
                    parts.extend(_extract_key_parts(child))
            return [p for p in parts if p]
        return []

    def _end_line(node) -> int:
        """Last line the node actually occupies, 1-based.

        A tree-sitter node that ends at column 0 stops at a line BOUNDARY: it
        holds no text on that row, so the row belongs to whatever comes next.
        The plain ``end_point[0] + 1`` therefore overshoots by one.

        It bites here because tree-sitter-toml runs a table to the start of the
        following table. Measured against ``fastapi`` at ``a64dfbbd``,
        ``[build-system]`` (lines 1-3, blank at 4) reported ``end_line=5``,
        which is the line holding ``[project]``, a different symbol entirely.
        ``byte_length`` was right throughout, so the two disagreed and only the
        line number was wrong.

        ⚠ Guarded against collapsing a single-line node: a node that starts and
        ends on the same row keeps that row whatever its end column.

        ⚠ **Deliberately scoped to TOML, and NOT applied to the other ~70
        ``end_point[0] + 1`` sites in this module.** Sampled across two corpora,
        python / go / typescript / javascript / json / css showed zero
        disagreement, because their symbol nodes end at the last token rather
        than at a boundary. Sweeping all of them would move line numbers for
        languages with no demonstrated defect. YAML DOES disagree, in the
        opposite direction (end_line UNDERSHOOTS by 1-2), which is a separate
        cause and must not be folded in here on this evidence.
        """
        row, col = node.end_point[0], node.end_point[1]
        if col == 0 and row > node.start_point[0]:
            return row
        return row + 1

    def _walk_node(node, parent_path: list[str] = None):
        """Walk the AST and extract symbols."""
        if parent_path is None:
            parent_path = []

        if node.type == "table":
            key_node = next((c for c in node.children if c.type in ("bare_key", "quoted_key", "dotted_key")), None)
            if key_node:
                key_parts = _extract_key_parts(key_node)
                if key_parts:
                    full_path = ".".join(parent_path + key_parts)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, full_path, "type"),
                        file=filename,
                        name=key_parts[-1],
                        qualified_name=full_path,
                        kind="type",
                        language="toml",
                        signature=f"[{full_path}]",
                        line=node.start_point[0] + 1,
                        end_line=_end_line(node),
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    new_path = parent_path + key_parts
                    for child in node.children:
                        parse_budget.checkpoint()
                        _walk_node(child, new_path)
            return

        if node.type == "table_array_element":
            key_node = next((c for c in node.children if c.type in ("bare_key", "quoted_key", "dotted_key")), None)
            if key_node:
                key_parts = _extract_key_parts(key_node)
                if key_parts:
                    full_path = ".".join(parent_path + key_parts)
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, full_path + "[]", "class"),
                        file=filename,
                        name=key_parts[-1] + "[]",
                        qualified_name=full_path,
                        kind="class",
                        language="toml",
                        signature=f"[[{full_path}]]",
                        line=node.start_point[0] + 1,
                        end_line=_end_line(node),
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    new_path = parent_path + key_parts
                    for child in node.children:
                        parse_budget.checkpoint()
                        _walk_node(child, new_path)
            return

        if node.type == "pair":
            key_node = None
            for child in node.children:
                parse_budget.checkpoint()
                if child.type in ("bare_key", "quoted_key", "dotted_key"):
                    key_node = child
                    break
            if key_node:
                key_parts = _extract_key_parts(key_node)
                if key_parts:
                    full_path = ".".join(parent_path + key_parts)
                    val_src = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
                    sig = " ".join(val_src.split())
                    if len(sig) > 100:
                        sig = sig[:97] + "..."
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, full_path, "constant"),
                        file=filename,
                        name=key_parts[-1],
                        qualified_name=full_path,
                        kind="constant",
                        language="toml",
                        signature=sig,
                        line=node.start_point[0] + 1,
                        end_line=_end_line(node),
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk_node(child, parent_path)

    _walk_node(tree.root_node)
    return symbols


def _parse_scss_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse SCSS files and extract variables, mixins, functions, rule sets, and at-rules.

    Extracted symbol kinds:
    - $variable declarations  → kind "constant"  (e.g. ``$primary-color: #333``)
    - @mixin definitions      → kind "function"   (e.g. ``@mixin flex-center($dir)``)
    - @function definitions   → kind "function"   (e.g. ``@function px-to-rem($px)``)
    - rule_set selectors      → kind "class"      (e.g. ``.container``, ``%placeholder``)
    - @media / @supports      → kind "type"       (e.g. ``@media (max-width: 768px)``)
    """
    try:
        parser = get_parser("scss")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _make(name: str, kind: str, node, signature: str) -> Symbol:
        return Symbol(
            id=make_symbol_id(filename, name, kind),
            file=filename,
            name=name,
            qualified_name=name,
            kind=kind,
            language="scss",
            signature=signature,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
        )

    def _selector_name(selectors_node) -> str:
        raw = " ".join(_text(selectors_node).split())
        return raw[:80] if len(raw) > 80 else raw

    def _walk(node) -> None:
        parse_budget.checkpoint()
        if node.type == "declaration":
            # Top-level $variable declarations
            prop = next((c for c in node.children if c.type == "property_name"), None)
            if prop is not None:
                prop_text = _text(prop)
                if prop_text.startswith("$"):
                    # Build a concise signature: $var: value
                    sig = " ".join(_text(node).split()).rstrip(";")
                    if len(sig) > 80:
                        sig = sig[:77] + "..."
                    symbols.append(_make(prop_text, "constant", node, sig))

        elif node.type == "mixin_statement":
            name_node = next((c for c in node.children if c.type == "identifier"), None)
            if name_node is not None:
                mixin_name = _text(name_node)
                params_node = next((c for c in node.children if c.type == "parameters"), None)
                sig = f"@mixin {mixin_name}"
                if params_node is not None:
                    sig += _text(params_node)
                symbols.append(_make(f"@mixin {mixin_name}", "function", node, sig))

        elif node.type == "function_statement":
            name_node = next((c for c in node.children if c.type == "identifier"), None)
            if name_node is not None:
                func_name = _text(name_node)
                params_node = next((c for c in node.children if c.type == "parameters"), None)
                sig = f"@function {func_name}"
                if params_node is not None:
                    sig += _text(params_node)
                symbols.append(_make(f"@function {func_name}", "function", node, sig))

        elif node.type == "rule_set":
            selectors_node = next((c for c in node.children if c.type == "selectors"), None)
            if selectors_node is not None:
                name = _selector_name(selectors_node)
                if name:
                    symbols.append(_make(name, "class", node, name))

        elif node.type in ("media_statement", "supports_statement"):
            first_line = _text(node).split("\n")[0].strip().rstrip("{").strip()
            if len(first_line) > 80:
                first_line = first_line[:77] + "..."
            if first_line:
                symbols.append(_make(first_line, "type", node, first_line))

    for child in tree.root_node.children:
        parse_budget.checkpoint()
        _walk(child)

    return symbols


def _parse_julia_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Julia source and extract functions, macros, structs, and modules.

    Julia's tree-sitter grammar nests function names inside a signature node:
      function_definition > signature > call_expression > identifier("name")
    Struct names live in a type_head node:
      struct_definition > type_head > identifier("Name")
    Module names are direct identifier children.
    """
    try:
        parser = get_parser("julia")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    #: How many wrappers a name resolver here will unwrap before giving up.
    #:
    #: ⚠⚠ ONE constant, asked by both resolvers. It was a literal `8` written
    #: twice, and "a third caller will copy it a third time" is not speculation
    #: in this function -- four bespoke name helpers were reached exactly that
    #: way (#738, #748, #749). Found in review of the second copy.
    #:
    #: ⚠ Conservative: the deepest real head nests TWICE
    #: (`binary_expression > parametrized_type_expression > identifier`), and
    #: overflow returns `None`, so an overrun fails closed to the pre-fix
    #: absence rather than to a fabricated name. Not a Floor -- it bounds a walk
    #: over a fixed wrapper set, it does not grade anything.
    _MAX_NAME_WRAPPERS = 8

    #: Nodes Julia wraps a callable head in without changing what it names:
    #: a `where` clause and a declared return type.
    _NAME_WRAPPERS = frozenset({"where_expression", "typed_expression"})

    def _callable_name(node) -> Optional[str]:
        """The declared name of a call-shaped head, through any wrapping.

        ⚠⚠ **ONE resolver, asked by BOTH the long and the short form, and the
        first version of #738 put the `where` unwrap in the short form only.**
        That made `f(x::T) where T = x` extract while
        `function f(x::T) where T ... end` still yielded nothing -- precisely the
        short-vs-long inconsistency #738's own note invokes to decline
        `Base.length(x) = 1`, created in the commit that invoked it. Found in
        review. The grammar puts `where_expression` in the same position for
        both (`signature > where_expression > call_expression` and
        `assignment > where_expression > call_expression`), so the fix belongs
        one layer down -- which also repaired the long form for free, a gap that
        predates #738 entirely.

        ⚠ The loop is a LOOP because `where` nests: `f(x::T) where T where S`
        is `where_expression > where_expression > call_expression`, and a
        one-level unwrap silently indexes nothing. Bounded, because an unbounded
        walk over a wrapper set is a hang waiting for a pathological input.

        ⚠ `typed_expression` is here for `f(x)::Int = x`, a declared return
        type. It does NOT admit `x::Int = 5`: that unwraps to an `identifier`,
        which is not a `call_expression`, so it stays a typed variable.

        ⚠ `operator` is accepted beside `identifier` because `+(a::P, b::P) = 1`
        defines an operator method and the grammar puts the operator token where
        the identifier would be. A QUALIFIED operator (`Base.:+`) still declines,
        like every other qualified form, because its callee is a
        `field_expression` -- consistent with the long form, which cannot name
        those either.
        """
        depth = 0
        while node is not None and node.type in _NAME_WRAPPERS:
            parse_budget.checkpoint()
            if depth >= _MAX_NAME_WRAPPERS:
                return None
            named = [c for c in node.children if c.is_named]
            node = named[0] if named else None
            depth += 1
        if node is None or node.type != "call_expression":
            return None
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in ("identifier", "operator"):
                return source[child.start_byte:child.end_byte]
        return None

    def _func_name(node) -> Optional[str]:
        """Extract the name from a `function_definition` via its `signature`."""
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "signature":
                named = [c for c in child.children if c.is_named]
                if not named:
                    return None
                head = named[0]
                if head.type == "identifier":
                    return source[head.start_byte:head.end_byte]
                return _callable_name(head)
        return None

    #: Nodes a Julia TYPE head wraps its name in without changing what it names:
    #: a parameter list (`Box{T}`) and the `<:` supertype declaration, which the
    #: grammar spells as an ordinary `binary_expression`.
    _TYPE_HEAD_WRAPPERS = frozenset({"parametrized_type_expression", "binary_expression"})

    def _type_head_name(node) -> Optional[str]:
        """The declared name of a type head, through any wrapping (#749).

        ⚠⚠ **ONE resolver, asked by every type form, and it is the FOURTH
        name helper this function needed before anyone asked why.** `_struct_name`
        read `type_head > identifier`, which is only the bare spelling, so seven
        of nine type shapes yielded nothing -- and the two that worked
        (`struct P`, `abstract type A end`) are the least common in real Julia,
        where a parametric or subtyped head is the ordinary case. `_callable_name`
        one screen up is the same answer to the same question for callable heads
        (#738); a fifth bespoke helper is how the first four happened.

        ⚠⚠ **The name is the LEFT operand, never "the first identifier
        found".** `struct S <: Super` mentions two identifiers and declares one,
        and `struct Box{T}` binds `T` for the head -- so a walk that collected
        identifiers would index a supertype living in another file, and a type
        parameter, as declarations here. **That failure is worse than the
        absence it replaces**, because a fabricated symbol looks correct in a
        result list while an absent one is merely missing.

        ⚠ A `binary_expression` is unwrapped by POSITION rather than by
        matching the `<:` token. The left operand of a type head is its name
        under any operator the grammar admits there, and keying on the spelling
        is what [[a-guard-written-against-a-spelling]] names -- the same reason
        `_callable_name` unwraps `where_expression` by node type and not by
        reading the word.

        ⚠ The loop is a LOOP because the wrappers NEST: `Q{T} <: Sup{T}` is
        `binary_expression > parametrized_type_expression > identifier`, so a
        one-level unwrap handles the two simple shapes and silently drops the
        combined one. Bounded, for the reason `_callable_name` is bounded.

        ⚠ The direct-identifier fallback is kept: `abstract_definition` reached
        it before this change and nothing establishes that every spelling of
        every type form builds a `type_head`.
        """
        head = None
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "type_head":
                head = child
                break
            if child.type == "identifier":
                return source[child.start_byte:child.end_byte]
        if head is None:
            return None

        named = [c for c in head.children if c.is_named]
        current = named[0] if named else None
        depth = 0
        while current is not None and current.type in _TYPE_HEAD_WRAPPERS:
            parse_budget.checkpoint()
            if depth >= _MAX_NAME_WRAPPERS:
                return None
            inner = [c for c in current.children if c.is_named]
            current = inner[0] if inner else None
            depth += 1
        if current is None or current.type != "identifier":
            return None
        return source[current.start_byte:current.end_byte]

    def _direct_name(node) -> Optional[str]:
        """Return first identifier child text."""
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "identifier":
                return source[child.start_byte:child.end_byte]
        return None

    def _short_function_name(node) -> Optional[str]:
        """Julia's short form `f(x) = x + 1`, which the grammar calls `assignment`.

        ⚠⚠ **There is no `short_function_definition` node kind (#738).** This
        extractor matched that literal for its whole life, it matched nothing,
        and nothing failed -- #722's shape, found only by #724's inventory. The
        spelling was UNESTABLISHED when the issue was filed; asked of the
        compiled grammar, a short form is an `assignment` whose left side is a
        call-shaped head.

        ⚠⚠ **The predicate is the SHAPE OF THE LEFT SIDE, and that is what keeps
        the blast radius equal to the defect.** An `assignment` is the most
        common statement in Julia, so matching the node type alone would index
        every variable in every Julia file as a function -- the widening #732
        took by accident in Kotlin and spent three review rounds undoing.
        Measured over 45 shapes in review, no ordinary assignment reaches this:
        `identifier` (`x = 1`, and `h = z -> z*2`), `index_expression`
        (`a[i] = 1`), `field_expression` (`a.b = 1`), `open_tuple`
        (`a, b = 1, 2`), compound and broadcast assignment, `for` bindings,
        keyword arguments and default parameters all decline.

        The name itself comes from `_callable_name`, which BOTH forms ask --
        see its note for why that matters and what it declines.
        """
        named = [c for c in node.children if c.is_named]
        if not named:
            return None
        return _callable_name(named[0])

    def _walk(node, scope: str = "") -> None:
        name: Optional[str] = None
        kind: Optional[str] = None

        if node.type == "function_definition":
            name = _func_name(node)
            kind = "function"
        elif node.type == "assignment":
            # The short form (#738). `_short_function_name` returns None for
            # every assignment that is not one, and `kind` stays None so the
            # node falls through to ordinary recursion.
            name = _short_function_name(node)
            kind = "function" if name else None
        elif node.type == "macro_definition":
            # ⚠⚠ `_func_name`, not a macro-shaped helper (#748). A macro's
            # `signature` nests its name exactly where a function's does
            # (`signature > call_expression > identifier`), so the two forms are
            # ONE question; `_direct_name` asked for a direct identifier child,
            # which a macro does not have, and every macro was dropped in
            # silence. `test_a_macro_and_a_function_are_named_by_the_same_path`
            # asserts the shared path on the product rather than on a tree read
            # once.
            name = _func_name(node)
            kind = "function"
        elif node.type == "struct_definition":
            # ⚠ `mutable_struct_definition` was the third dead literal in this
            # tuple and is REMOVED, not fixed: the grammar has no such node kind
            # and spells `mutable struct X` as an ordinary `struct_definition`,
            # which this branch already matched -- so unlike #737 and #738 it
            # cost nothing and hid nothing. It is gone because a reader who
            # checks the grammar after those two finds a third literal matching
            # nothing and cannot tell which kind it is.
            # `test_a_mutable_struct_still_extracts` proves the removal is safe.
            name = _type_head_name(node)
            kind = "type"
        elif node.type == "abstract_definition":
            name = _type_head_name(node) or _direct_name(node)
            kind = "type"
        elif node.type == "module_definition":
            name = _direct_name(node)
            kind = "class"

        if name and kind:
            qualified = f"{scope}.{name}" if scope else name
            sym = Symbol(
                id=make_symbol_id(filename, qualified, kind),
                file=filename,
                name=name,
                qualified_name=qualified,
                kind=kind,
                language="julia",
                signature=source[node.start_byte:node.start_byte + min(120, node.end_byte - node.start_byte)].split("\n")[0].strip(),
                docstring="",
                line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                byte_offset=node.start_byte,
                byte_length=node.end_byte - node.start_byte,
                content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
            )
            symbols.append(sym)
            new_scope = qualified if node.type == "module_definition" else scope
            for child in node.children:
                parse_budget.checkpoint()
                _walk(child, new_scope)
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


def _groovy_blank_annotation_args(source_bytes: bytes) -> tuple[bytes, dict[int, int]]:
    """Blank the argument list of each leading Groovy annotation (L-453).

    tree-sitter-groovy reads a bare `@Name` as its own `decorate` node, but
    `@Name(args)` breaks the declaration after it into ERROR, so a Spring
    `@GetMapping("/x")` method was not indexed at all. The arguments are
    replaced by spaces (newlines kept) so every offset in the parsed tree is
    the file's own; the returned map takes the end of an annotation's name to
    the end of its argument list, so the decorator text is read back from the
    ORIGINAL bytes.

    Only annotations that open a line, or follow another such annotation on
    it, are touched: an `@x(` later in a line is left alone. A line inside a
    `'''` string that starts with `@x(` is blanked too; only the parse copy
    changes, and the string's own text is read from the source.
    """
    out = bytearray(source_bytes)
    ends: dict[int, int] = {}
    n = len(source_bytes)
    pos = 0
    while pos < n:
        parse_budget.checkpoint()
        # Line start: skip indentation, then read a run of annotations.
        while pos < n and source_bytes[pos] in (32, 9):
            parse_budget.checkpoint()
            pos += 1
        while pos < n and source_bytes[pos] == 64:  # "@"
            parse_budget.checkpoint()
            name_end = pos + 1
            while name_end < n and (chr(source_bytes[name_end]).isalnum() or source_bytes[name_end] in (95, 46, 36)):
                parse_budget.checkpoint()
                name_end += 1
            if name_end == pos + 1 or source_bytes[pos + 1:name_end] == b"interface":
                break
            k = name_end
            while k < n and source_bytes[k] in (32, 9):
                parse_budget.checkpoint()
                k += 1
            if k < n and source_bytes[k] == 40:  # "("
                depth = 0
                j = k
                quote = 0
                while j < n:
                    parse_budget.checkpoint()
                    c = source_bytes[j]
                    if quote:
                        if c == 92:  # backslash escape
                            j += 2
                            continue
                        if c == quote:
                            quote = 0
                    elif c in (34, 39):
                        quote = c
                    elif c == 40:
                        depth += 1
                    elif c == 41:
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                    j += 1
                if depth != 0:
                    break  # unbalanced: leave the file as written
                for m in range(k, j):
                    parse_budget.checkpoint()
                    if out[m] not in (10, 13):
                        out[m] = 32
                ends[name_end] = j
                k = j
            pos = k
            while pos < n and source_bytes[pos] in (32, 9):
                parse_budget.checkpoint()
                pos += 1
        nl = source_bytes.find(b"\n", pos)
        if nl < 0:
            break
        pos = nl + 1
    return bytes(out), ends


def _parse_groovy_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Groovy source and extract classes, interfaces, and methods.

    tree-sitter-groovy uses a low-level grammar: all constructs are 'command'
    nodes containing 'unit' (keyword/type/name) and 'block' children.

    Class:     command > unit[identifier("class")] + block[unit[identifier(Name)]]
    Interface: command > unit[identifier("interface")] + block[unit[identifier(Name)]]
    Method:    command > unit[identifier(type)] + block[unit[func[identifier(name), arg_block]]]
    Def func:  command > unit[identifier("def")] + block[unit[func[identifier(name), arg_block]]]
    """
    try:
        parser = get_parser("groovy")
    except Exception:
        return []

    # L-453: annotation arguments are blanked to parse; every text read below
    # comes from the ORIGINAL bytes at the same offsets.
    parse_bytes, annotation_ends = _groovy_blank_annotation_args(source_bytes)
    tree = parser.parse(parse_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    CONTAINER_KEYWORDS = {"class", "interface", "enum", "trait", "record"}

    def _decorations(node) -> list[str]:
        """The annotations a `command` carries, as written (L-453)."""
        found: list[str] = []
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "decorate":
                end = annotation_ends.get(child.end_byte, child.end_byte)
                found.append(source[child.start_byte:end])
        return found

    def _id_text(node) -> Optional[str]:
        """Return text if node is an identifier, else None."""
        if node.type == "identifier":
            return source[node.start_byte:node.end_byte]
        return None

    def _first_id_in_unit(unit_node) -> Optional[str]:
        """Get first identifier text inside a 'unit' node."""
        for child in unit_node.children:
            parse_budget.checkpoint()
            t = _id_text(child)
            if t:
                return t
        return None

    def _func_name_in_unit(unit_node) -> Optional[str]:
        """Find a func > identifier name inside a unit node."""
        for child in unit_node.children:
            parse_budget.checkpoint()
            if child.type == "func":
                for sub in child.children:
                    parse_budget.checkpoint()
                    t = _id_text(sub)
                    if t:
                        return t
        return None

    def _assigned_names(node) -> list[tuple[int, str]]:
        """Every name this `command` ASSIGNS, as (child index, name) (#779).

        ⚠⚠ **The test is the SOURCE TEXT of the operator, not the shape of the
        tree, and the first version got that wrong.** tree-sitter-groovy has no
        field node and no assignment node: it emits `unit` runs and `operators`
        tokens, and it splits `==` into TWO adjacent `operators` nodes each
        holding a bare `=`. So a scan for "has an `operators` child containing
        `=`" indexed `check tally == 1` as a field named `tally`. Worse,
        `!=` yields ONE `operators(=)` with the `!` dropped, making it
        byte-identical in the tree to a real `=` -- no count, adjacency or
        ERROR-sibling test can separate them.

        Reading the bytes between the name and the value settles all of them:
        `=` is an assignment, `==`, `!=`, `<=`, `>=`, `&&` and `+` are not.
        That is the property; everything else was a spelling.

        ⚠ Returning every assignment, not the first, is what makes
        `int a = 1, b = 2` two fields. The Apex branch already says why
        (`reading only the first would index half a line`); this grammar
        separates them with `arg_spliter` and the loop does not care.
        """
        kids = [c for c in node.children if c.type != "\n"]
        found: list[tuple[int, str]] = []
        for i, child in enumerate(kids):
            parse_budget.checkpoint()
            if child.type != "operators" or i == 0:
                continue
            name_node = kids[i - 1]
            if name_node.type != "unit":
                continue
            # ⚠ A declared name sits at the START of the command (after its
            # type and modifiers) or after an `arg_spliter`. One preceded by an
            # `operators` is on the VALUE side: `int a = b = 1` declares `a`
            # and assigns to an existing `b`, and emitting `b` would FABRICATE
            # a member. Absence is the safe error here; invention is not.
            if i < 2 or kids[i - 2].type == "operators":
                continue
            # The whole contiguous run of `operators`, because `==` is two
            # adjacent nodes and stopping at the first reads it as `=`.
            end = i
            while end + 1 < len(kids) and kids[end + 1].type == "operators":
                parse_budget.checkpoint()
                end += 1
            if end + 1 >= len(kids):
                continue  # nothing assigned
            if source[child.start_byte:kids[end].end_byte] != "=":
                continue  # `==`, `<=>`, `&&`, ...
            # Nothing but whitespace between the name and the operator: `!=`
            # drops its `!` from the tree and is otherwise identical to `=`.
            if source[name_node.end_byte:child.start_byte].strip():
                continue
            name = _first_id_in_unit(name_node)
            if name:
                found.append((node.children.index(name_node), name))
        return found

    def _own_end(node):
        """The last child that is not the line break ending the command (L-477).

        A `command` owns the newline after it, so its end point is the next
        line's start: every symbol ended one line late, and a call on that line
        fell inside the symbol's span, where the delete check reads it as the
        symbol's own text.
        """
        for child in reversed(node.children):
            parse_budget.checkpoint()
            if source[child.start_byte:child.end_byte].strip():
                return child
        return node

    def _has_body(node) -> bool:
        """Does this command carry a `{ ... }` body (L-477)?"""
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "block" and any(c.type == "{" for c in child.children):
                return True
        return False

    def _is_bare_body(node) -> bool:
        """A command that is only a `{ ... }` block: a body on its own line."""
        if node is None or node.type != "command":
            return False
        kids = [c for c in node.children if source[c.start_byte:c.end_byte].strip()]
        if len(kids) != 1 or kids[0].type != "block":
            return False
        # The grammar can open the block with a zero-width node.
        opened = [c for c in kids[0].children if c.end_byte > c.start_byte]
        return bool(opened) and opened[0].type == "{"

    def _span(start_node, end_node) -> dict:
        end = _own_end(end_node)
        return dict(
            line=start_node.start_point[0] + 1,
            end_line=end.end_point[0] + 1,
            byte_offset=start_node.start_byte,
            byte_length=end.end_byte - start_node.start_byte,
            content_hash=compute_content_hash(source_bytes[start_node.start_byte:end.end_byte]),
        )

    def _walk_commands(nodes, parent: Optional[Symbol] = None) -> None:
        """Walk a list of sibling nodes looking for command patterns."""
        # L-453: an annotation on its own line is its own `command`, so it is
        # held until the declaration that follows it.
        pending: list[str] = []
        nodes = list(nodes)
        commands = [n for n in nodes if n.type == "command"]
        following = {id(a): b for a, b in zip(commands, commands[1:])}
        for node in nodes:
            parse_budget.checkpoint()
            if node.type != "command":
                continue

            units = [c for c in node.children if c.type == "unit"]
            block = next((c for c in node.children if c.type == "block"), None)

            own = _decorations(node)
            if not units:
                pending = pending + own if own and block is None else []
                continue
            decorators = pending + own
            pending = []

            first_kw = _first_id_in_unit(units[0])

            # Class / interface / enum / trait declaration
            if first_kw in CONTAINER_KEYWORDS and block:
                # Name is in second unit, or first unit of block
                class_name: Optional[str] = None
                if len(units) >= 2:
                    class_name = _first_id_in_unit(units[1])
                if not class_name:
                    block_units = [c for c in block.children if c.type == "unit"]
                    if block_units:
                        class_name = _first_id_in_unit(block_units[0])

                if class_name:
                    qualified, owner_id = _member_of(parent, class_name)
                    kind = "type" if first_kw in ("interface", "enum", "trait") else "class"
                    sym = Symbol(
                        id=make_symbol_id(filename, qualified, kind),
                        file=filename,
                        name=class_name,
                        qualified_name=qualified,
                        kind=kind,
                        language="groovy",
                        signature=f"{first_kw} {class_name}",
                        docstring="",
                        **_span(node, node),
                        parent=owner_id,
                        decorators=decorators,
                    )
                    symbols.append(sym)
                    # Recurse into class body
                    _walk_commands(block.children, parent=sym)
                continue

            # Method / function: has a unit containing a func node.
            # Two patterns:
            #   Interface/top-level: command > unit("type") + unit(func("name")) + ...
            #   Class method:        command > unit("type") + block(unit(func("name")) + {})
            # Check direct unit children first, then units inside the block.
            units_to_check = list(units)
            if block:
                units_to_check += [c for c in block.children if c.type == "unit"]
            found_method = False
            for unit in units_to_check:
                parse_budget.checkpoint()
                method_name = _func_name_in_unit(unit)
                if method_name:
                    # L-477: the grammar spells a call `f(x)` exactly as it
                    # spells a declaration's name, so a script's `println
                    # f(x)`, `def r = f(x)` and `assert f(x)` were each
                    # indexed as a definition of `f`, and the real `f` read
                    # safe to delete. A name after `=` is a value, at any
                    # level (a field's initializer included). At script level
                    # a declaration also needs a type, `def` or modifier
                    # before the name and a `{ ... }` body, on its own line or
                    # the next; a class body holds no statements, so its
                    # bodyless interface methods stay declarations.
                    anchor = unit if unit in node.children else block
                    before = node.children[:node.children.index(anchor)]
                    if any(c.type == "operators" for c in before):
                        continue
                    end_node = node
                    if parent is None:
                        if not any(c.type == "unit" for c in before):
                            continue
                        if not _has_body(node):
                            nxt = following.get(id(node))
                            if not _is_bare_body(nxt):
                                continue
                            end_node = nxt
                    qualified, owner_id = _member_of(parent, method_name)
                    kind = "method" if parent is not None else "function"
                    # Build a readable signature from source
                    raw = source[node.start_byte:node.start_byte + min(120, node.end_byte - node.start_byte)]
                    sig = raw.split("{")[0].strip()
                    sym = Symbol(
                        id=make_symbol_id(filename, qualified, kind),
                        file=filename,
                        name=method_name,
                        qualified_name=qualified,
                        kind=kind,
                        language="groovy",
                        signature=sig,
                        docstring="",
                        **_span(node, end_node),
                        parent=owner_id,
                        decorators=decorators,
                    )
                    symbols.append(sym)
                    found_method = True
                    break
            if found_method or parent is None:
                continue

            # #779: a class's state was never extracted. This grammar has NO
            # field node -- a field is a `command` whose units are bare
            # identifiers and which ASSIGNS, so the assignment is what has to
            # be identified, and `_assigned_names` is where that lives.
            assignments = _assigned_names(node)
            if not assignments:
                continue
            first_name_index = assignments[0][0]
            leading = [
                _first_id_in_unit(c)
                for c in node.children[:first_name_index]
                if c.type == "unit"
            ]
            leading = [w for w in leading if w]
            # ⚠ At least one unit before the name -- a type or `def`. Without
            # it this is `tally = 1`, an assignment to an existing field rather
            # than a declaration of a new one.
            if not leading:
                continue
            # `static final` is Groovy's constant spelling, as in Java and
            # Apex: the language has no `const` to prefer over it. Declarators
            # after the first share the line's modifiers, as they do in Java.
            kind = "constant" if {"static", "final"} <= set(leading) else "field"
            raw = source[node.start_byte:node.end_byte]
            signature = raw.strip().splitlines()[0][:120] if raw.strip() else ""
            for _, field_name in assignments:
                parse_budget.checkpoint()
                qualified, owner_id = _member_of(parent, field_name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename,
                    name=field_name,
                    qualified_name=qualified,
                    kind=kind,
                    language="groovy",
                    signature=signature or field_name,
                    docstring="",
                    **_span(node, node),
                    parent=owner_id,
                    decorators=decorators,
                ))

    _walk_commands(tree.root_node.children)
    return symbols


def _parse_autohotkey_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from AutoHotkey v2 source files using regex line-scanning.

    AutoHotkey is not available in tree-sitter-language-pack, so this extractor
    uses regex patterns with brace-depth tracking to identify:

    - Top-level functions:  ``FuncName(params) {`` or ``FuncName(params) => expr``
    - Classes:              ``class ClassName [extends Base] {``
    - Methods:              indented ``[static] MethodName(params) {`` inside a class
    - Hotkeys:              ``F1::action``, ``#n::{ ... }``, ``^!Del::`` etc.
    - #HotIf directives:   ``#HotIf WinActive(...)`` / ``#HotIf`` (reset)

    Only declarations whose opening ``{`` (or fat-arrow ``=>``) appears on the
    same line are recognised; next-line-brace style is not supported for
    function/method detection (to avoid false positives on bare call sites).
    Class declarations whose ``{`` appears on the following line ARE handled
    correctly via speculative depth tracking.
    """
    import re

    source = source_bytes.decode("utf-8", errors="replace")
    lines = source.splitlines()
    symbols: list[Symbol] = []

    # class ClassName [extends Base] { optional comment
    CLASS_RE = re.compile(
        r'^\s*class\s+([A-Za-z_]\w*)(?:\s+extends\s+([A-Za-z_]\w*))?\s*(\{)?\s*(?:;.*)?$',
        re.IGNORECASE,
    )
    # [static] FuncName(params) { or => (declaration, not a bare call)
    FUNC_RE = re.compile(
        r'^(\s*)(static\s+)?([A-Za-z_]\w*)\s*\(([^)]*)\)\s*(?:=>|\{)',
        re.IGNORECASE,
    )
    # Hotkey: Key:: or Key::Action (at top level, not indented inside a class)
    # Matches modifier combos like #n::, ^!Del::, F1::, ~RButton::RunScript()
    HOTKEY_RE = re.compile(
        r'^([~*$!^#+<>*&\w]+::(?:[^{;\s][^;]*?)?)\s*(?:;.*)?$',
    )
    # #HotIf [expression]
    HOTIF_RE = re.compile(
        r'^#HotIf(?:\s+(.+?))?\s*(?:;.*)?$',
        re.IGNORECASE,
    )
    _KEYWORDS = frozenset({
        "if", "while", "for", "loop", "catch", "switch", "try", "else",
        "class", "return", "throw", "until",
    })

    depth = 0
    # Stack of (class_name, min_depth_inside_class)
    class_stack: list[tuple[str, int]] = []

    def _current_class() -> "Optional[str]":
        return class_stack[-1][0] if class_stack else None

    for line_no, raw_line in enumerate(lines, start=1):
        # Strip inline ; comments for analysis (preserve original for nothing else)
        parse_budget.checkpoint()
        stripped = re.sub(r'\s*;[^\n]*$', '', raw_line).rstrip()
        if not stripped.strip():
            continue

        # ── Class declaration ─────────────────────────────────────────────
        cm = CLASS_RE.match(stripped)
        if cm:
            class_name = cm.group(1)
            extends = cm.group(2)
            has_brace = cm.group(3) is not None
            sig = f"class {class_name}"
            if extends:
                sig += f" extends {extends}"
            sym = Symbol(
                id=make_symbol_id(filename, class_name, "class"),
                file=filename,
                name=class_name,
                qualified_name=class_name,
                kind="class",
                language="autohotkey",
                signature=sig,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            if has_brace:
                depth += 1
                class_stack.append((class_name, depth))
            else:
                # Brace expected on next non-blank line; speculatively reserve depth+1
                class_stack.append((class_name, depth + 1))
            continue

        # ── Update brace depth for this line ──────────────────────────────
        opens = stripped.count("{")
        closes = stripped.count("}")
        depth += opens - closes
        # Pop classes whose body we have left
        while class_stack and depth < class_stack[-1][1]:
            parse_budget.checkpoint()
            class_stack.pop()

        # ── #HotIf directive ──────────────────────────────────────────────
        hif = HOTIF_RE.match(stripped)
        if hif:
            expr = (hif.group(1) or "").strip()
            # "#HotIf" alone resets the context; still worth indexing as a marker
            name = f"#HotIf {expr}" if expr else "#HotIf"
            sig = name
            sym = Symbol(
                id=make_symbol_id(filename, name, "constant"),
                file=filename,
                name=name,
                qualified_name=name,
                kind="constant",
                language="autohotkey",
                signature=sig,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        # ── Hotkey definition ─────────────────────────────────────────────
        # Only index at top level (depth == 0, no current class context)
        if not class_stack and depth == 0:
            hk = HOTKEY_RE.match(stripped)
            if hk:
                hotkey_def = hk.group(1)
                # Split into trigger and (optional) single-line action
                parts = hotkey_def.split("::", 1)
                trigger = parts[0]
                action = parts[1].strip() if len(parts) > 1 and parts[1].strip() else ""
                sig = f"{trigger}::{action}" if action else f"{trigger}::"
                sym = Symbol(
                    id=make_symbol_id(filename, sig, "constant"),
                    file=filename,
                    name=trigger,
                    qualified_name=sig,
                    kind="constant",
                    language="autohotkey",
                    signature=sig,
                    line=line_no,
                    end_line=line_no,
                )
                symbols.append(sym)
                continue

        # ── Function / method declaration ─────────────────────────────────
        fm = FUNC_RE.match(stripped)
        if not fm:
            continue
        indent = fm.group(1)
        is_static = bool(fm.group(2))
        func_name = fm.group(3)
        params = fm.group(4).strip()

        if func_name.lower() in _KEYWORDS:
            continue

        cls = _current_class()
        if cls and indent:
            qualified = f"{cls}.{func_name}"
            kind = "method"
            parent_id = make_symbol_id(filename, cls, "class")
        else:
            qualified = func_name
            kind = "function"
            parent_id = None

        prefix = "static " if is_static else ""
        sig = f"{prefix}{func_name}({params})"
        sym = Symbol(
            id=make_symbol_id(filename, qualified, kind),
            file=filename,
            name=func_name,
            qualified_name=qualified,
            kind=kind,
            language="autohotkey",
            signature=sig,
            parent=parent_id,
            line=line_no,
            end_line=line_no,
        )
        symbols.append(sym)

    return symbols


def _parse_xml_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse XML/XUL source and extract meaningful symbols.

    XML and XUL (Mozilla's XML User Interface Language) share the same
    tree-sitter-xml grammar.  Unlike code languages, XML has no functions
    or classes — the extractable symbols are:

      - Document root element (<window>, <page>, <root>) -> type symbol
      - Elements with id/name/key identity attributes -> constant symbols
        (id takes priority; name and key are checked as fallbacks)
        qualified_name encodes element type: tag::value (e.g. block::foundationConcrete)
      - <script src="..."> references -> function symbols

    Preceding <!-- ... --> comments are captured as docstrings.
    """
    try:
        parser = get_parser("xml")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []
    root_extracted = False

    def _tag_name(node) -> Optional[str]:
        """Extract the tag name from an element node.

        For element nodes, the tag name is the first Name child inside
        the STag or EmptyElemTag child.
        """
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in ("STag", "EmptyElemTag"):
                for sub in child.children:
                    parse_budget.checkpoint()
                    if sub.type == "Name":
                        return source[sub.start_byte:sub.end_byte]
                return None
        return None

    def _get_attr(node, attr_name: str) -> Optional[str]:
        """Get the value of a named attribute from an element node.

        Walks through the element's STag or EmptyElemTag to find
        Attribute children, then matches by Name and extracts AttValue.
        """
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in ("STag", "EmptyElemTag"):
                for attr in child.children:
                    parse_budget.checkpoint()
                    if attr.type == "Attribute":
                        a_name = None
                        a_value = None
                        for sub in attr.children:
                            parse_budget.checkpoint()
                            if sub.type == "Name":
                                a_name = source[sub.start_byte:sub.end_byte]
                            elif sub.type == "AttValue":
                                # AttValue includes surrounding quotes
                                raw = source[sub.start_byte:sub.end_byte]
                                a_value = raw.strip('"').strip("'")
                        if a_name == attr_name and a_value is not None:
                            return a_value
        return None

    def _preceding_comment(node) -> str:
        """Collect preceding <!-- ... --> XML comment siblings as a docstring.

        In tree-sitter-xml, CharData whitespace nodes sit between Comment and
        element siblings, so we skip over them.  For root elements whose
        prev sibling is the prolog, we look for Comments inside the prolog.
        """
        lines: list[str] = []
        prev = node.prev_named_sibling

        # Skip CharData whitespace to find Comments
        while prev and prev.type == "CharData":
            parse_budget.checkpoint()
            prev = prev.prev_named_sibling

        # For root elements, comments may be inside the prolog
        if prev and prev.type == "prolog":
            # Walk prolog children in reverse to find trailing Comments
            for child in reversed(prev.children):
                parse_budget.checkpoint()
                if child.type == "Comment":
                    raw = source[child.start_byte:child.end_byte]
                    if raw.startswith("<!--"):
                        raw = raw[4:]
                    if raw.endswith("-->"):
                        raw = raw[:-3]
                    raw = raw.strip()
                    if raw:
                        lines.insert(0, raw)
                elif child.type != "CharData":
                    break  # Stop at non-comment, non-whitespace
            return "\n".join(lines) if lines else ""

        while prev and prev.type == "Comment":
            parse_budget.checkpoint()
            raw = source[prev.start_byte:prev.end_byte]
            # Strip <!-- and --> delimiters
            if raw.startswith("<!--"):
                raw = raw[4:]
            if raw.endswith("-->"):
                raw = raw[:-3]
            raw = raw.strip()
            if raw:
                lines.insert(0, raw)
            prev = prev.prev_named_sibling
            # Skip CharData whitespace between consecutive comments
            while prev and prev.type == "CharData":
                parse_budget.checkpoint()
                prev = prev.prev_named_sibling
        return "\n".join(lines) if lines else ""

    def _walk(node) -> None:
        nonlocal root_extracted

        if node.type == "element":
            tag = _tag_name(node)
            if not tag:
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child)
                return

            # 1. Document root element -> type symbol
            if not root_extracted and node.parent and node.parent.type == "document":
                root_extracted = True
                # Build signature from tag + key attributes
                attrs = []
                elem_id = _get_attr(node, "id")
                title = _get_attr(node, "title")
                xmlns = _get_attr(node, "xmlns")
                if elem_id:
                    attrs.append(f'id="{elem_id}"')
                if title:
                    attrs.append(f'title="{title}"')
                if xmlns:
                    # Shorten long namespace URIs
                    short_ns = xmlns.rsplit("/", 1)[-1] if "/" in xmlns else xmlns
                    attrs.append(f'xmlns="...{short_ns}"')
                attr_str = " " + " ".join(attrs) if attrs else ""
                signature = f"<{tag}{attr_str}>"
                docstring = _preceding_comment(node)

                sym = Symbol(
                    id=make_symbol_id(filename, tag, "type"),
                    file=filename,
                    name=tag,
                    qualified_name=tag,
                    kind="type",
                    language="xml",
                    signature=signature,
                    docstring=docstring,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)

            # 2. <script src="..."> references -> function symbol
            if tag == "script":
                src = _get_attr(node, "src")
                if src:
                    name = src.rsplit("/", 1)[-1] if "/" in src else src
                    signature = f'<script src="{src}"/>'
                    docstring = _preceding_comment(node)

                    sym = Symbol(
                        id=make_symbol_id(filename, name, "function"),
                        file=filename,
                        name=name,
                        qualified_name=src,
                        kind="function",
                        language="xml",
                        signature=signature,
                        docstring=docstring,
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    )
                    symbols.append(sym)

            # 3. Elements with id/name/key attribute -> constant symbol
            # Priority: id > name > key (first match wins to avoid duplicates)
            elem_id = _get_attr(node, "id")
            elem_name = _get_attr(node, "name")
            elem_key = _get_attr(node, "key")
            ident_attr, ident_val = next(
                ((a, v) for a, v in (("id", elem_id), ("name", elem_name), ("key", elem_key)) if v),
                (None, None),
            )
            if ident_val:
                signature = f'<{tag} {ident_attr}="{ident_val}"/>'
                docstring = _preceding_comment(node)

                sym = Symbol(
                    id=make_symbol_id(filename, ident_val, "constant"),
                    file=filename,
                    name=ident_val,
                    qualified_name=f"{tag}::{ident_val}",
                    kind="constant",
                    language="xml",
                    signature=signature,
                    docstring=docstring,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(sym)

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


_KEY_TEXT_LOADER = None


def _key_text_loader():
    """A SafeLoader whose mapping KEYS keep their source text.

    ⚠⚠ PyYAML implements YAML 1.1, which resolves ``on`` / ``off`` / ``yes`` /
    ``no`` to booleans **as keys**. A GitHub workflow's ``on:`` therefore
    arrived as the key ``True``, and every workflow we index carried a symbol
    literally named ``True``.

    ⚠ **The naming was the visible half. The silent half is key LOSS.** ``on``
    and ``yes`` both resolve to ``True``, and ``off`` and ``no`` both to
    ``False``, so four distinct keys collapse into two and the later one
    overwrites the earlier without a word. Measured on a document with all
    four: ``safe_load`` returned 6 keys where the source had 8.

    Only keys are affected. Values keep ordinary YAML semantics, so
    ``strict: true`` is still the boolean ``True`` and ``count: 42`` is still
    ``42``. Merge keys (``<<:``) still resolve, because ``flatten_mapping`` runs
    first exactly as it does in the stock constructor.
    """
    global _KEY_TEXT_LOADER
    if _KEY_TEXT_LOADER is not None:
        return _KEY_TEXT_LOADER

    import yaml as _yaml

    class _KeyTextLoader(_yaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        loader.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            parse_budget.checkpoint()
            if isinstance(key_node, _yaml.ScalarNode):
                key = key_node.value  # raw source text, no 1.1 coercion
            else:
                key = loader.construct_object(key_node, deep=deep)
                if isinstance(key, list):
                    key = tuple(key)
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _KeyTextLoader.add_constructor(
        _yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    _KEY_TEXT_LOADER = _KeyTextLoader
    return _KEY_TEXT_LOADER


def _load_yaml_data(source: str):
    """Load YAML content, returning None on parser/import failure.

    Mapping keys keep their source text; see :func:`_key_text_loader`.
    """
    try:
        import yaml as _yaml
    except ImportError:
        return None
    try:
        docs = [
            doc
            for doc in _yaml.load_all(source, Loader=_key_text_loader())
            if doc is not None
        ]
    except Exception:
        logger.debug("YAML load failed", exc_info=True)
        return None
    if not docs:
        return None
    if len(docs) == 1:
        return docs[0]
    return docs


def _build_line_offsets(source: str) -> tuple[list[str], list[int]]:
    """Return source lines plus cumulative UTF-8 byte offsets."""
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        parse_budget.checkpoint()
        offsets.append(offsets[-1] + len(line.encode("utf-8")))
    return lines, offsets


def _find_line(lines: list[str], text: str, after: int = 0) -> int:
    """Find the first 1-based line containing text after a starting index.

    ⚠ Substring matching, and a not-found result that returns ``after + 1``
    rather than admitting failure. Both are load-bearing for the callers that
    still use it (Ansible task/role names are free text, not keys, so they have
    no anchor to match on). New key-shaped lookups should use
    :func:`_find_key_line`, which is exact and honest about missing.
    """
    needle = str(text).strip().lower()
    if not needle:
        return max(after + 1, 1)
    for idx in range(max(after, 0), len(lines)):
        parse_budget.checkpoint()
        if needle in lines[idx].lower():
            return idx + 1
    return max(after + 1, 1)


#: Returned by :func:`_find_key_line` when the key is not on any candidate line.
KEY_NOT_FOUND = 0


def _find_key_line(lines: list[str], key: str, after: int = 0) -> int:
    """1-based line where ``key`` appears as a mapping key, or :data:`KEY_NOT_FOUND`.

    Replaces three compounding defects in the ``_find_line`` path, all measured
    2026-08-04 against `.github/workflows/health-radar-comment.yml`, where a
    five-key step block resolved to lines 31 / 32 / 33 / 34 / 35 and only the
    last was right:

    1. **Substring matching.** ``needle in line`` let ``id:`` match ``run-id:``.
       The key is now anchored to the start of the line's content, after
       indentation and an optional ``- `` list marker, and must be followed by
       a colon. ``run-id:`` can no longer answer for ``id``.
    2. **Silent fabricated fallback.** Not-found returned ``after + 1``, which
       is simply the next line dressed up as a located match. Two of the five
       keys above were fabricated that way. This returns
       :data:`KEY_NOT_FOUND`, and the caller routes that to a zero byte extent
       so the symbol yields nothing rather than somebody else's text.
    3. (The third, a cursor that starts past the item's own key, is fixed at
       the call site in ``_walk_yaml_value``, not here.)

    Quoted keys (``"on":``) are matched too, since YAML permits them.
    """
    name = str(key).strip()
    if not name:
        return KEY_NOT_FOUND
    pattern = re.compile(
        r"^\s*(?:-\s+)?(?:['\"])?" + re.escape(name) + r"(?:['\"])?\s*:",
        re.IGNORECASE,
    )
    for idx in range(max(after, 0), len(lines)):
        parse_budget.checkpoint()
        if pattern.match(lines[idx]):
            return idx + 1
    return KEY_NOT_FOUND


def _byte_start(offsets: list[int], line_1based: int) -> int:
    """Return the byte offset for a 1-based line number."""
    idx = line_1based - 1
    return offsets[idx] if 0 <= idx < len(offsets) else 0


def _byte_span(offsets: list[int], line_1based: int) -> tuple[int, int]:
    """Real byte extent of a 1-based source line, newline included.

    ``offsets`` holds ``len(lines) + 1`` entries, so line L runs from
    ``offsets[L-1]`` to ``offsets[L]``.

    Returns a length of 0 when the line is out of range. A zero extent makes
    the reader return nothing, which is the honest outcome for a symbol we
    cannot locate; the alternative is a plausible-looking slice of somebody
    else's text.
    """
    idx = line_1based - 1
    if idx < 0 or idx + 1 >= len(offsets):
        return _byte_start(offsets, line_1based), 0
    return offsets[idx], offsets[idx + 1] - offsets[idx]


def _scalar_signature(name: str, value: object) -> str:
    """Render a short key/value signature for scalar YAML values."""
    text = repr(value)
    if len(text) > 80:
        text = text[:77] + "..."
    return f"{name}: {text}"


def _append_virtual_symbol(
    symbols: list[Symbol],
    filename: str,
    language: str,
    name: str,
    qualified_name: str,
    kind: str,
    signature: str,
    line: int,
    offsets: list[int],
    docstring: str = "",
    parent: Optional[str] = None,
    lines: Optional[list[str]] = None,
) -> str:
    """Append a synthesized symbol located at a real line of the source.

    ⚠⚠ **`byte_length` used to be `len(signature)`, and `signature` is a
    RECONSTRUCTION, not a quotation.** ``byte_offset`` indexed the file while
    ``byte_length`` measured a string built from parsed data, so the two came
    from different universes and their product was a slice of arbitrary bytes.
    Measured 2026-08-04: this held for **237 of 237** virtual symbols. In
    `health-radar-comment.yml` the `uses` key (signature
    ``uses: 'actions/download-artifact@...'``, 74 bytes) returned 74 bytes of
    two entirely different sibling keys. YAML round-tripping also inflates:
    ``name: Health Radar Comment`` is 27 bytes of source and its reconstructed
    signature is 28, because the reconstruction adds quotes.

    The extent now describes the actual source line, so ``byte_offset`` and
    ``byte_length`` are finally in the same coordinate system.

    ``lines`` is optional only so that no caller silently breaks; pass it
    whenever it is in scope. With it, ``content_hash`` covers the same bytes
    the extent names, which is what lets ``verify`` succeed. Without it the
    hash still covers the signature, and ``content_verified`` stays False as
    it does today.
    """
    payload = signature.encode("utf-8")
    symbol_id = make_symbol_id(filename, qualified_name, kind)
    start, length = _byte_span(offsets, line)
    hashed = payload
    if lines is not None and 0 <= line - 1 < len(lines):
        hashed = lines[line - 1].encode("utf-8")
    symbols.append(Symbol(
        id=symbol_id,
        file=filename,
        name=name,
        qualified_name=qualified_name,
        kind=kind,
        language=language,
        signature=signature,
        docstring=docstring,
        parent=parent,
        line=line,
        end_line=line,
        byte_offset=start,
        byte_length=length,
        content_hash=compute_content_hash(hashed),
    ))
    return symbol_id


def _yaml_line_map(source: str) -> dict:
    """Map each YAML path to the TRUE 1-based line of its key, from node marks.

    ``yaml.compose`` returns the document as nodes carrying source marks, so a
    key's line is read rather than searched for. This removes an entire defect
    class instead of narrowing it.

    ⚠ **The text-search locator it replaces could not be repaired by patching.**
    Measured against this oracle: the original scan agreed with the truth on
    ~73% of comparable symbols. Anchoring the key match and refusing on a miss
    took it to 96.5%. An attempt to close the rest, by advancing a parent's
    cursor past a nested block, made it *worse* (89.6%), because a text cursor
    has no notion of where a block ends: every heuristic traded one class of
    mislocation for another. Node marks have no such ambiguity.

    Paths are built with exactly the same segment rules as
    :func:`_walk_yaml_value`, including :func:`_yaml_list_item_segment`, so
    lookups line up. Returns an empty dict when the document will not compose,
    and the caller falls back to the search path.

    ⚠ **`yaml` is imported LOCALLY as ``_yaml`` throughout this module, never at
    module scope.** The first version of this function said ``yaml.compose``,
    raised ``NameError``, and a broad ``except Exception`` turned that into a
    silently empty map, so the node-mark path never executed while its
    measurements looked fine. The excepts below are narrow for exactly that
    reason: a programming error here must surface, not degrade.
    """
    try:
        import yaml as _yaml
    except ImportError:  # optional dep; degrades to the search path
        return {}
    try:
        root = _yaml.compose(source)
    except _yaml.YAMLError:
        return {}
    if root is None:
        return {}

    out: dict = {}

    def _plain(node) -> object:
        """Shallow view, enough for :func:`_yaml_list_item_segment`."""
        if isinstance(node, _yaml.MappingNode):
            shallow = {}
            for k, v in node.value:
                parse_budget.checkpoint()
                if isinstance(k, _yaml.ScalarNode) and isinstance(v, _yaml.ScalarNode):
                    shallow[str(k.value)] = str(v.value)
            return shallow
        if isinstance(node, _yaml.ScalarNode):
            return str(node.value)
        return None

    def walk(node, path_parts: list[str]) -> None:
        if isinstance(node, _yaml.MappingNode):
            for key_node, value_node in node.value:
                parse_budget.checkpoint()
                if not isinstance(key_node, _yaml.ScalarNode):
                    continue
                parts = path_parts + [str(key_node.value)]
                out.setdefault(".".join(parts), key_node.start_mark.line + 1)
                walk(value_node, parts)
        elif isinstance(node, _yaml.SequenceNode):
            for index, item in enumerate(node.value):
                parse_budget.checkpoint()
                parts = path_parts + [_yaml_list_item_segment(_plain(item), index)]
                out.setdefault(".".join(parts), item.start_mark.line + 1)
                walk(item, parts)

    walk(root, [])
    return out


def _yaml_list_item_segment(item: object, index: int) -> str:
    """Prefer semantic list item names over raw indices when possible."""
    if isinstance(item, dict):
        for key in ("name", "key", "id"):
            parse_budget.checkpoint()
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return f"[{index}]"


def _walk_yaml_value(
    value: object,
    path_parts: list[str],
    filename: str,
    language: str,
    symbols: list[Symbol],
    lines: list[str],
    offsets: list[int],
    after_line: int = 0,
    line_map: Optional[dict] = None,
) -> int:
    """Recursively extract structural symbols from generic YAML content.

    ``line_map`` carries true line numbers read from YAML node marks
    (:func:`_yaml_line_map`). When it holds this symbol's path, that line wins;
    the text search is only a fallback for documents that will not compose.

    Returns the highest 1-based line this walk consumed, so a caller can move
    its own cursor past a nested block.

    ⚠ Without that, a parent's cursor stayed near the block it descended into
    and a later sibling could match a NESTED key of the same name. Measured on
    `docker-compose.yml`: the top-level `volumes` (line 41) bound to a
    service-level `volumes:` at line 21.
    """
    if isinstance(value, dict):
        # ⚠ The scan starts AT `after_line`, not after it. A list item is
        # identified by its own `name:` line, and the previous code then began
        # the dict walk on the FOLLOWING line, so the item's own `name` key
        # could never match itself and bound to a nested `name:` further down
        # instead (measured: a step's `name` resolved to its `with.name`).
        cursor = max(after_line - 1, 0)
        last = cursor
        for key, child in value.items():
            parse_budget.checkpoint()
            key_name = str(key)
            qualified_name = ".".join(path_parts + [key_name]) if path_parts else key_name
            line = (line_map or {}).get(qualified_name) or _find_key_line(lines, key_name, cursor)
            # ⚠ Only advance past a key we actually LOCATED. Advancing on a
            # miss is what made the old cascade compound: one wrong answer
            # pushed the cursor forward and corrupted every sibling after it.
            if line != KEY_NOT_FOUND:
                cursor = line
                last = max(last, line)
            next_cursor = (line + 1) if line != KEY_NOT_FOUND else after_line
            if isinstance(child, (dict, list)):
                kind = "type"
                signature = f"{key_name}:"
                _append_virtual_symbol(
                    symbols, filename, language, key_name, qualified_name, kind, signature, line, offsets,
                    lines=lines,
                )
                child_last = _walk_yaml_value(
                    child, path_parts + [key_name], filename, language, symbols, lines, offsets,
                    next_cursor, line_map,
                )
                last = max(last, child_last)
            else:
                signature = _scalar_signature(key_name, child)
                _append_virtual_symbol(
                    symbols,
                    filename,
                    language,
                    key_name,
                    qualified_name,
                    "constant",
                    signature,
                    line,
                    offsets,
                    lines=lines,
                )
        return last
    elif isinstance(value, list):
        cursor = after_line
        last = cursor
        for index, child in enumerate(value):
            parse_budget.checkpoint()
            segment = _yaml_list_item_segment(child, index)
            mapped = (line_map or {}).get(
                ".".join(path_parts + [segment]) if path_parts else segment
            )
            if mapped:
                item_line = mapped
            elif isinstance(child, dict) and isinstance(child.get("name"), str):
                item_line = _find_line(lines, str(child["name"]), cursor - 1)
            elif path_parts:
                item_line = _find_line(lines, path_parts[-1], cursor - 1)
            else:
                item_line = cursor or 1
            cursor = item_line + 1
            # ⚠ Hand the child its OWN line, not the line after it. The item is
            # identified by its `name:` line, and that line also holds the
            # item's `name` KEY. Passing `item_line + 1` here is what made a
            # step's own `name` unfindable, so it bound to a nested `name:`
            # further down the block instead.
            next_cursor = item_line
            last = max(last, item_line)
            if isinstance(child, (dict, list)):
                child_last = _walk_yaml_value(
                    child, path_parts + [segment], filename, language, symbols, lines, offsets,
                    next_cursor, line_map,
                )
                last = max(last, child_last)
        return last
    return after_line


def _parse_yaml_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse generic YAML and extract structural symbols from keys and containers."""
    source = source_bytes.decode("utf-8", errors="replace")
    data = _load_yaml_data(source)
    if not isinstance(data, (dict, list)):
        return []

    lines, offsets = _build_line_offsets(source)
    line_map = _yaml_line_map(source)
    symbols: list[Symbol] = []
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        cursor = 0
        for item in data:
            parse_budget.checkpoint()
            _walk_yaml_value(item, [], filename, "yaml", symbols, lines, offsets, cursor, line_map)
            cursor += 1
        return symbols
    _walk_yaml_value(data, [], filename, "yaml", symbols, lines, offsets, 0, line_map)
    return symbols


def _looks_like_ansible_play(item: object) -> bool:
    """Heuristic for Ansible playbook entries."""
    return isinstance(item, dict) and any(
        key in item for key in ("hosts", "tasks", "handlers", "pre_tasks", "post_tasks", "roles")
    )


def _ansible_task_name(task: dict, index: int) -> str:
    """Pick a stable display name for an Ansible task."""
    name = task.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    skip = {
        "name", "when", "vars", "register", "tags", "loop", "with_items",
        "delegate_to", "become", "become_user", "notify", "listen",
        "environment", "args", "retries", "delay", "until", "changed_when",
        "failed_when", "loop_control", "ignore_errors", "import_tasks",
        "include_tasks", "block", "rescue", "always",
    }
    for key in task:
        parse_budget.checkpoint()
        if key not in skip:
            return str(key)
    return f"task_{index + 1}"


def _ansible_role_name(role: object, index: int) -> str:
    """Extract a role name from roles entries."""
    if isinstance(role, str) and role.strip():
        return role.strip()
    if isinstance(role, dict):
        for key in ("role", "name"):
            parse_budget.checkpoint()
            value = role.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return f"role_{index + 1}"


def _append_ansible_tasks(
    symbols: list[Symbol],
    filename: str,
    offsets: list[int],
    lines: list[str],
    section_name: str,
    tasks: object,
    scope_name: str,
    parent_id: Optional[str] = None,
    start_line: int = 0,
) -> None:
    """Append Ansible task-like entries as function symbols."""
    if not isinstance(tasks, list):
        return
    cursor = start_line
    for index, task in enumerate(tasks):
        parse_budget.checkpoint()
        if not isinstance(task, dict):
            continue
        task_name = _ansible_task_name(task, index)
        line = _find_line(lines, task_name, cursor - 1)
        if line == cursor and task_name.startswith("task_"):
            line = _find_line(lines, "-", cursor - 1)
        cursor = line
        qualified_name = f"{scope_name}.{section_name}.{task_name}"
        signature = f"{section_name} {task_name}"
        docstring = ""
        when_clause = task.get("when")
        if isinstance(when_clause, str) and when_clause.strip():
            docstring = f"when: {when_clause.strip()}"
        _append_virtual_symbol(
            symbols,
            filename,
            "ansible",
            task_name,
            qualified_name,
            "function",
            signature,
            line,
            offsets,
            docstring=docstring,
            parent=parent_id,
        )


def _append_ansible_vars(
    symbols: list[Symbol],
    filename: str,
    offsets: list[int],
    lines: list[str],
    values: object,
    scope_name: str,
    after_line: int = 0,
) -> None:
    """Append Ansible variable symbols from nested mapping structures."""
    if isinstance(values, dict):
        cursor = after_line
        for key, child in values.items():
            parse_budget.checkpoint()
            key_name = str(key)
            qualified_name = f"{scope_name}.{key_name}" if scope_name else key_name
            line = _find_line(lines, f"{key_name}:", cursor - 1)
            next_cursor = line + 1
            cursor = next_cursor
            if isinstance(child, dict):
                _append_virtual_symbol(
                    symbols, filename, "ansible", key_name, qualified_name, "type", f"{key_name}:", line, offsets
                )
                _append_ansible_vars(symbols, filename, offsets, lines, child, qualified_name, next_cursor)
            elif isinstance(child, list):
                _append_virtual_symbol(
                    symbols, filename, "ansible", key_name, qualified_name, "type", f"{key_name}:", line, offsets
                )
                list_cursor = next_cursor
                for idx, item in enumerate(child):
                    parse_budget.checkpoint()
                    segment = _yaml_list_item_segment(item, idx)
                    if isinstance(item, dict):
                        item_line = list_cursor
                        if isinstance(item.get("name"), str) and item["name"].strip():
                            item_line = _find_line(lines, item["name"], list_cursor - 1)
                        item_cursor = item_line + 1
                        _append_ansible_vars(
                            symbols, filename, offsets, lines, item, f"{qualified_name}.{segment}", item_cursor
                        )
                        list_cursor = item_cursor
            else:
                _append_virtual_symbol(
                    symbols,
                    filename,
                    "ansible",
                    key_name,
                    qualified_name,
                    "constant",
                    _scalar_signature(key_name, child),
                    line,
                    offsets,
                )


def _parse_ansible_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse common Ansible YAML structures such as plays, tasks, roles, and vars."""
    source = source_bytes.decode("utf-8", errors="replace")
    data = _load_yaml_data(source)
    if not isinstance(data, (dict, list)):
        return []

    lower = filename.lower().replace("\\", "/")
    lines, offsets = _build_line_offsets(source)
    symbols: list[Symbol] = []

    is_var_file = any(marker in lower for marker in ("/group_vars/", "/host_vars/", "/vars/", "/defaults/"))
    is_task_file = any(marker in lower for marker in ("/tasks/", "/handlers/"))

    if isinstance(data, list) and any(_looks_like_ansible_play(item) for item in data):
        cursor = 0
        for index, play in enumerate(data):
            parse_budget.checkpoint()
            if not isinstance(play, dict):
                continue
            play_name = play.get("name")
            if not isinstance(play_name, str) or not play_name.strip():
                hosts = play.get("hosts")
                if isinstance(hosts, str) and hosts.strip():
                    play_name = f"play {hosts.strip()}"
                else:
                    play_name = f"play_{index + 1}"
            play_line = _find_line(lines, str(play_name), cursor - 1)
            cursor = play_line
            host_text = play.get("hosts")
            docstring = f"hosts: {host_text}" if isinstance(host_text, str) and host_text.strip() else ""
            play_id = _append_virtual_symbol(
                symbols,
                filename,
                "ansible",
                str(play_name),
                str(play_name),
                "class",
                f"play {play_name}",
                play_line,
                offsets,
                docstring=docstring,
            )
            for section in ("pre_tasks", "tasks", "post_tasks", "handlers"):
                parse_budget.checkpoint()
                _append_ansible_tasks(
                    symbols, filename, offsets, lines, section, play.get(section), str(play_name), play_id, play_line
                )
            roles = play.get("roles")
            if isinstance(roles, list):
                role_cursor = play_line
                for role_index, role in enumerate(roles):
                    parse_budget.checkpoint()
                    role_name = _ansible_role_name(role, role_index)
                    role_line = _find_line(lines, role_name, role_cursor - 1)
                    role_cursor = role_line
                    _append_virtual_symbol(
                        symbols,
                        filename,
                        "ansible",
                        role_name,
                        f"{play_name}.roles.{role_name}",
                        "type",
                        f"role {role_name}",
                        role_line,
                        offsets,
                        parent=play_id,
                    )
        return symbols

    if is_task_file and isinstance(data, list):
        section = "handlers" if "/handlers/" in lower else "tasks"
        scope_name = section.rstrip("s")
        _append_ansible_tasks(symbols, filename, offsets, lines, section, data, scope_name, None, 1)
        return symbols

    if is_var_file and isinstance(data, dict):
        _append_ansible_vars(symbols, filename, offsets, lines, data, "")
        return symbols

    _walk_yaml_value(data, [], filename, "ansible", symbols, lines, offsets)
    return symbols


def _parse_openapi_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse OpenAPI/Swagger spec and extract path operations and schemas as symbols.

    Extracts:
    - Path operations (GET /users, POST /users/{id}, ...) -> function symbols
    - Component schemas (v3) / definitions (v2)           -> type symbols

    Requires pyyaml for YAML files; JSON files use the stdlib json module.
    Returns [] gracefully if parsing fails or pyyaml is not installed.
    """
    source = source_bytes.decode("utf-8", errors="replace")
    is_json = filename.lower().endswith(".json")
    symbols: list[Symbol] = []

    # Parse structured data
    data: object = None
    if is_json:
        try:
            import json as _json
            data = _json.loads(source)
        except Exception:
            return symbols
    else:
        try:
            import yaml as _yaml  # optional dep; degrades gracefully
            data = _yaml.safe_load(source)
        except Exception:
            return symbols

    if not isinstance(data, dict):
        return symbols

    # Verify this is actually an OpenAPI/Swagger document
    if "openapi" not in data and "swagger" not in data and "paths" not in data:
        return symbols

    # Pre-compute per-line byte offsets for accurate line->byte mapping
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for ln in lines:
        parse_budget.checkpoint()
        offsets.append(offsets[-1] + len(ln.encode("utf-8")))

    def _find_line(text: str, after: int = 0) -> int:
        t = text.lower()
        for i in range(after, len(lines)):
            parse_budget.checkpoint()
            if t in lines[i].lower():
                return i + 1
        return max(after + 1, 1)

    def _byte_start(line_1based: int) -> int:
        idx = line_1based - 1
        return offsets[idx] if 0 <= idx < len(offsets) else 0

    HTTP_METHODS = ("get", "post", "put", "delete", "patch", "options", "head")

    # Path operations
    for path_str, path_item in (data.get("paths") or {}).items():
        parse_budget.checkpoint()
        if not isinstance(path_item, dict):
            continue
        path_line = _find_line(str(path_str))
        for method in HTTP_METHODS:
            parse_budget.checkpoint()
            op = path_item.get(method)
            if not isinstance(op, dict):
                continue
            symbol_name = f"{method.upper()} {path_str}"
            op_line = _find_line(method, path_line - 1)
            summary = (op.get("summary") or op.get("description") or "").strip()
            op_id = (op.get("operationId") or "").strip()
            signature = symbol_name
            if op_id:
                signature += f"  # {op_id}"
            elif summary:
                signature += f"  # {summary[:60]}"
            bs = _byte_start(op_line)
            sym = Symbol(
                id=make_symbol_id(filename, symbol_name, "function"),
                file=filename,
                name=symbol_name,
                qualified_name=symbol_name,
                kind="function",
                language="openapi",
                signature=signature,
                docstring=summary,
                line=op_line,
                end_line=op_line,
                byte_offset=bs,
                byte_length=len(signature.encode("utf-8")),
                content_hash=compute_content_hash(signature.encode("utf-8")),
            )
            symbols.append(sym)

    # Schemas: components/schemas (v3) or definitions (v2)
    schemas: dict = {}
    components = data.get("components") or {}
    if isinstance(components, dict):
        schemas = components.get("schemas") or {}
    if not schemas:
        schemas = data.get("definitions") or {}

    for schema_name, schema_def in (schemas or {}).items():
        parse_budget.checkpoint()
        if not isinstance(schema_def, dict):
            continue
        description = (schema_def.get("description") or "").strip()
        schema_type = schema_def.get("type", "object")
        signature = f"schema {schema_name}"
        if schema_type and schema_type != "object":
            signature += f": {schema_type}"
        schema_line = _find_line(str(schema_name))
        bs = _byte_start(schema_line)
        sym = Symbol(
            id=make_symbol_id(filename, schema_name, "type"),
            file=filename,
            name=schema_name,
            qualified_name=schema_name,
            kind="type",
            language="openapi",
            signature=signature,
            docstring=description,
            line=schema_line,
            end_line=schema_line,
            byte_offset=bs,
            byte_length=len(signature.encode("utf-8")),
            content_hash=compute_content_hash(signature.encode("utf-8")),
        )
        symbols.append(sym)

    return symbols


def _parse_asm_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from assembly source files using regex line-scanning.

    No tree-sitter grammar covers the breadth of assembler dialects used in
    retro and embedded development, so this extractor uses regex patterns to
    support multiple assembler syntaxes in a single pass:

    - **WLA-DX** (65816/Z80/6502/SPC700): ``.section``, ``.macro``/``.endm``,
      ``.define``/``.def``, ``.struct``/``.endst``, ``.enum``/``.ende``,
      ``.ramsection``, ``.proc``/``.endproc``
    - **NASM/YASM**: ``section``, ``%define``, ``%macro``/``%endmacro``,
      ``equ``, ``struc``/``endstruc``
    - **GAS (GNU Assembler)**: ``.text``/``.data``/``.bss``, ``.set``/``.equ``,
      ``.macro``/``.endm``, ``.type``
    - **CA65 (cc65)**: ``.segment``, ``.proc``/``.endproc``,
      ``.macro``/``.endmacro``, ``.define``

    Symbol mapping:
      - Labels (``name:``) -> **function** (local ``_``-prefixed labels excluded)
      - Sections (``.section``, ``section``, ``.segment``) -> **class**
      - Macros (``.macro``, ``%macro``) -> **function**
      - Constants (``.define``, ``.def``, ``.set``, ``.equ``, ``%define``, ``equ``) -> **constant**
      - Structs (``.struct``, ``struc``) -> **type**
      - Procedures (``.proc``) -> **function**
      - Named enum members inside ``.enum``/``.ende`` -> **constant**

    Preceding ``;``-style comments are captured as docstrings.
    """
    import re

    source = source_bytes.decode("utf-8", errors="replace")
    lines = source.splitlines()
    symbols: list[Symbol] = []

    # --- Regex patterns ---

    # Labels: "name:" at column 0 (no leading whitespace = global label)
    # Excludes anonymous labels (+, -, ++, etc.) and _prefixed local labels
    LABEL_RE = re.compile(
        r'^([A-Za-z][A-Za-z0-9_.]*)\s*:',
    )

    # Sections: .section "name" [type], .ramsection "name" [...]
    SECTION_RE = re.compile(
        r'^\s*\.(?:section|ramsection)\s+"([^"]+)"',
        re.IGNORECASE,
    )
    # NASM-style: section .text / section .data / section .bss
    NASM_SECTION_RE = re.compile(
        r'^\s*section\s+(\.\w+)',
        re.IGNORECASE,
    )
    # CA65-style: .segment "CODE"
    CA65_SEGMENT_RE = re.compile(
        r'^\s*\.segment\s+"([^"]+)"',
        re.IGNORECASE,
    )

    # Macros: .macro NAME, %macro NAME [nargs]
    MACRO_START_RE = re.compile(
        r'^\s*[.%](?:macro|macrocall)\s+([A-Za-z_]\w*)',
        re.IGNORECASE,
    )
    MACRO_END_RE = re.compile(
        r'^\s*[.%](?:endm|endmacro)\b',
        re.IGNORECASE,
    )

    # Constants: .define NAME value, .def NAME value
    WLADX_DEFINE_RE = re.compile(
        r'^\s*\.(?:define|def)\s+([A-Za-z_][A-Za-z0-9_.]*)\s+(.*)',
        re.IGNORECASE,
    )
    # GAS style: .set NAME, value / .equ NAME, value
    GAS_CONST_RE = re.compile(
        r'^\s*\.(?:set|equ)\s+([A-Za-z_]\w*)\s*,\s*(.*)',
        re.IGNORECASE,
    )
    # NASM style: %define NAME value
    NASM_DEFINE_RE = re.compile(
        r'^\s*%define\s+([A-Za-z_]\w*)\s*(.*)',
        re.IGNORECASE,
    )
    # EQU constant: NAME equ VALUE or NAME = VALUE (may be indented)
    EQU_RE = re.compile(
        r'^\s*([A-Za-z_][A-Za-z0-9_.]*)\s+(?:equ|EQU|=)\s+(.*)',
    )

    # Structs: .struct NAME, .STRUCT NAME, struc NAME (NASM)
    STRUCT_START_RE = re.compile(
        r'^\s*\.?(?:struct|struc)\s+([A-Za-z_]\w*)',
        re.IGNORECASE,
    )
    STRUCT_END_RE = re.compile(
        r'^\s*\.?(?:endst|endstruc|ends)\b',
        re.IGNORECASE,
    )

    # Enums: .enum [value] [export] (WLA-DX)
    ENUM_START_RE = re.compile(
        r'^\s*\.enum\b',
        re.IGNORECASE,
    )
    ENUM_END_RE = re.compile(
        r'^\s*\.ende\b',
        re.IGNORECASE,
    )
    # Enum member: NAME db/dw/ds/dsb/dsw (WLA-DX enum body syntax)
    ENUM_MEMBER_RE = re.compile(
        r'^([A-Za-z_][A-Za-z0-9_.]*)\s+(?:db|dw|dl|ds|dsb|dsw)\b',
    )

    # Procedures: .proc NAME (CA65 / WLA-DX)
    PROC_RE = re.compile(
        r'^\s*\.proc\s+([A-Za-z_]\w*)',
        re.IGNORECASE,
    )

    # Comment line (for docstring extraction): ; or @ prefixed
    COMMENT_RE = re.compile(r'^\s*[;@]\s?(.*)')

    # --- State tracking ---
    current_section: Optional[str] = None
    current_section_id: Optional[str] = None
    in_struct = False
    in_enum = False
    in_macro = False
    in_block_comment = False
    pending_comments: list[str] = []

    def _flush_docstring() -> str:
        """Collect pending comment lines into a docstring and clear."""
        if not pending_comments:
            return ""
        doc = "\n".join(pending_comments)
        pending_comments.clear()
        return doc

    def _make_qualified(name: str) -> str:
        """Qualify a symbol name with the current section."""
        if current_section:
            return f"{current_section}::{name}"
        return name

    for line_no, raw_line in enumerate(lines, start=1):
        parse_budget.checkpoint()
        line = raw_line.rstrip()
        stripped = line.strip()

        # --- C-style block comment tracking (/* ... */) ---
        if in_block_comment:
            if "*/" in stripped:
                in_block_comment = False
            continue
        if stripped.startswith("/*"):
            if "*/" not in stripped[2:]:
                in_block_comment = True
            continue

        # Blank lines reset pending comment accumulation
        if not stripped:
            pending_comments.clear()
            continue

        # --- Collect comments for docstrings ---
        cm = COMMENT_RE.match(line)
        if cm and not in_struct and not in_enum:
            pending_comments.append(cm.group(1).rstrip())
            continue

        # --- Struct end ---
        if in_struct and STRUCT_END_RE.match(line):
            in_struct = False
            pending_comments.clear()
            continue

        # --- Struct start ---
        sm = STRUCT_START_RE.match(line)
        if sm and not in_struct and not in_macro:
            struct_name = sm.group(1)
            docstring = _flush_docstring()
            sym = Symbol(
                id=make_symbol_id(filename, struct_name, "type"),
                file=filename,
                name=struct_name,
                qualified_name=struct_name,
                kind="type",
                language="asm",
                signature=f".struct {struct_name}",
                docstring=docstring,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            in_struct = True
            continue

        # Inside a struct body — skip field definitions
        if in_struct:
            pending_comments.clear()
            continue

        # --- Enum end ---
        if in_enum and ENUM_END_RE.match(line):
            in_enum = False
            pending_comments.clear()
            continue

        # --- Enum start ---
        if ENUM_START_RE.match(line) and not in_enum and not in_macro:
            in_enum = True
            pending_comments.clear()
            continue

        # --- Enum members ---
        if in_enum:
            em_match = ENUM_MEMBER_RE.match(line.strip())
            if em_match:
                member_name = em_match.group(1)
                docstring = _flush_docstring()
                sym = Symbol(
                    id=make_symbol_id(filename, member_name, "constant"),
                    file=filename,
                    name=member_name,
                    qualified_name=member_name,
                    kind="constant",
                    language="asm",
                    signature=member_name,
                    docstring=docstring,
                    line=line_no,
                    end_line=line_no,
                )
                symbols.append(sym)
            pending_comments.clear()
            continue

        # --- Macro end ---
        if in_macro and MACRO_END_RE.match(line):
            in_macro = False
            pending_comments.clear()
            continue

        # Inside a macro body — skip template content
        if in_macro:
            pending_comments.clear()
            continue

        # --- Macro start ---
        mm = MACRO_START_RE.match(line)
        if mm:
            macro_name = mm.group(1)
            docstring = _flush_docstring()
            sym = Symbol(
                id=make_symbol_id(filename, macro_name, "function"),
                file=filename,
                name=macro_name,
                qualified_name=macro_name,
                kind="function",
                language="asm",
                signature=f".macro {macro_name}",
                docstring=docstring,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            in_macro = True
            continue

        # --- Section / segment ---
        sec = SECTION_RE.match(line)
        if not sec:
            sec = NASM_SECTION_RE.match(line)
        if not sec:
            sec = CA65_SEGMENT_RE.match(line)
        if sec:
            section_name = sec.group(1)
            docstring = _flush_docstring()
            current_section = section_name
            current_section_id = make_symbol_id(filename, section_name, "class")
            sym = Symbol(
                id=current_section_id,
                file=filename,
                name=section_name,
                qualified_name=section_name,
                kind="class",
                language="asm",
                signature=line.strip(),
                docstring=docstring,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        # --- Section end (.ends) resets section context ---
        if re.match(r'^\s*\.ends\b', line, re.IGNORECASE):
            current_section = None
            current_section_id = None
            pending_comments.clear()
            continue

        # --- Procedure (.proc NAME) ---
        pm = PROC_RE.match(line)
        if pm:
            proc_name = pm.group(1)
            docstring = _flush_docstring()
            qualified = _make_qualified(proc_name)
            sym = Symbol(
                id=make_symbol_id(filename, qualified, "function"),
                file=filename,
                name=proc_name,
                qualified_name=qualified,
                kind="function",
                language="asm",
                signature=f".proc {proc_name}",
                docstring=docstring,
                parent=current_section_id,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        # --- Constants ---
        const_match = WLADX_DEFINE_RE.match(line)
        if not const_match:
            const_match = GAS_CONST_RE.match(line)
        if not const_match:
            const_match = NASM_DEFINE_RE.match(line)
        if const_match:
            const_name = const_match.group(1)
            const_value = const_match.group(2).split(";")[0].strip()
            docstring = _flush_docstring()
            sym = Symbol(
                id=make_symbol_id(filename, const_name, "constant"),
                file=filename,
                name=const_name,
                qualified_name=const_name,
                kind="constant",
                language="asm",
                signature=f"{const_name} = {const_value}" if const_value else const_name,
                docstring=docstring,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        equ_match = EQU_RE.match(line)
        if equ_match:
            const_name = equ_match.group(1)
            const_value = equ_match.group(2).split(";")[0].strip()
            docstring = _flush_docstring()
            sym = Symbol(
                id=make_symbol_id(filename, const_name, "constant"),
                file=filename,
                name=const_name,
                qualified_name=const_name,
                kind="constant",
                language="asm",
                signature=f"{const_name} = {const_value}" if const_value else const_name,
                docstring=docstring,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        # --- Labels (name:) ---
        lm = LABEL_RE.match(line)
        if lm:
            label_name = lm.group(1)
            # Skip local labels (_prefixed in WLA-DX — scoped to section)
            if label_name.startswith("_"):
                pending_comments.clear()
                continue
            docstring = _flush_docstring()
            qualified = _make_qualified(label_name)
            sym = Symbol(
                id=make_symbol_id(filename, qualified, "function"),
                file=filename,
                name=label_name,
                qualified_name=qualified,
                kind="function",
                language="asm",
                signature=f"{label_name}:",
                docstring=docstring,
                parent=current_section_id,
                line=line_no,
                end_line=line_no,
            )
            symbols.append(sym)
            continue

        # Non-matching line — clear pending comments
        pending_comments.clear()

    return symbols


# ---------------------------------------------------------------------------
# VHDL
# ---------------------------------------------------------------------------

_VHDL_ENTITY = _re.compile(
    r"^\s*entity\s+(\w+)\s+is\b", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_ARCHITECTURE = _re.compile(
    r"^\s*architecture\s+(\w+)\s+of\s+(\w+)\s+is\b", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_PACKAGE = _re.compile(
    r"^\s*package\s+(?:body\s+)?(\w+)\s+is\b", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_PROCESS = _re.compile(
    r"^\s*(\w+)\s*:\s*process\b", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_FUNCTION = _re.compile(
    r"^\s*(?:(?:pure|impure)\s+)?function\s+(\w+)", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_PROCEDURE = _re.compile(
    r"^\s*procedure\s+(\w+)", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_COMPONENT = _re.compile(
    r"^\s*component\s+(\w+)\b", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_SIGNAL = _re.compile(
    r"^\s*signal\s+(\w+)\s*:", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_CONSTANT = _re.compile(
    r"^\s*constant\s+(\w+)\s*:", _re.IGNORECASE | _re.MULTILINE
)
_VHDL_TYPE = _re.compile(
    r"^\s*(?:sub)?type\s+(\w+)\s+is\b", _re.IGNORECASE | _re.MULTILINE
)


def _parse_vhdl_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from VHDL source using regex line-scanning."""
    source = source_bytes.decode("utf-8", errors="replace")
    symbols: list[Symbol] = []

    _line_of = _line_numbers(source)

    for m in _VHDL_ENTITY.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="vhdl",
            signature=f"entity {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_ARCHITECTURE.finditer(source):
        parse_budget.checkpoint()
        arch_name, entity_name = m.group(1), m.group(2)
        qualified = f"{entity_name}.{arch_name}"
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified, "class"),
            file=filename, name=arch_name, qualified_name=qualified,
            kind="class", language="vhdl",
            signature=f"architecture {arch_name} of {entity_name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_PACKAGE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="vhdl",
            signature=f"package {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_PROCESS.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="vhdl",
            signature=f"{name}: process",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_FUNCTION.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="vhdl",
            signature=f"function {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_PROCEDURE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="vhdl",
            signature=f"procedure {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_COMPONENT.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename, name=name, qualified_name=name,
            kind="type", language="vhdl",
            signature=f"component {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_SIGNAL.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename, name=name, qualified_name=name,
            kind="constant", language="vhdl",
            signature=f"signal {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_CONSTANT.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename, name=name, qualified_name=name,
            kind="constant", language="vhdl",
            signature=f"constant {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VHDL_TYPE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename, name=name, qualified_name=name,
            kind="type", language="vhdl",
            signature=f"type {name}",
            docstring="", line=ln, end_line=ln,
        ))

    symbols.sort(key=lambda s: s.line)
    return symbols


# ---------------------------------------------------------------------------
# Verilog / SystemVerilog
# ---------------------------------------------------------------------------

_VERILOG_MODULE = _re.compile(
    r"^\s*module\s+(\w+)", _re.MULTILINE
)
_VERILOG_INTERFACE = _re.compile(
    r"^\s*interface\s+(\w+)", _re.MULTILINE
)
_VERILOG_CLASS = _re.compile(
    r"^\s*(?:virtual\s+)?class\s+(\w+)", _re.MULTILINE
)
_VERILOG_FUNCTION = _re.compile(
    r"^\s*(?:(?:static|virtual|protected|local)\s+)*function\s+(?:(?:automatic|static)\s+)?(?:(?:void|[\w]+(?:\s*\[[^\]]*\])?)\s+)?(\w+)\s*[;(]",
    _re.MULTILINE,
)
_VERILOG_TASK = _re.compile(
    r"^\s*(?:(?:static|virtual|protected|local)\s+)*task\s+(?:(?:automatic|static)\s+)?(\w+)\s*[;(]",
    _re.MULTILINE,
)
_VERILOG_PACKAGE = _re.compile(
    r"^\s*package\s+(\w+)\s*;", _re.MULTILINE
)
_VERILOG_TYPEDEF = _re.compile(
    r"^\s*typedef\s+(?:(?:enum|struct|union)\b[^{;]*)?(?:\{[^}]*\}\s*)?(\w+)\s*;",
    _re.MULTILINE | _re.DOTALL,
)
_VERILOG_TYPEDEF_SIMPLE = _re.compile(
    r"^\s*typedef\s+\w+(?:\s+\w+)*(?:\s*\[[^\]]*\])?\s+(\w+)\s*;",
    _re.MULTILINE,
)
_VERILOG_PARAM = _re.compile(
    r"^\s*(?:localparam|parameter)\s+(?:\w+\s+)?(\w+)\s*=",
    _re.MULTILINE,
)
_VERILOG_DEFINE = _re.compile(
    r"^\s*`define\s+(\w+)", _re.MULTILINE
)


def _parse_verilog_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Verilog/SystemVerilog source using regex."""
    source = source_bytes.decode("utf-8", errors="replace")
    symbols: list[Symbol] = []

    _line_of = _line_numbers(source)

    for m in _VERILOG_MODULE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="verilog",
            signature=f"module {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_INTERFACE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="verilog",
            signature=f"interface {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_CLASS.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="verilog",
            signature=f"class {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_FUNCTION.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="verilog",
            signature=f"function {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_TASK.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="verilog",
            signature=f"task {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_PACKAGE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="verilog",
            signature=f"package {name}",
            docstring="", line=ln, end_line=ln,
        ))

    typedef_names: set[str] = set()
    for m in _VERILOG_TYPEDEF.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        typedef_names.add(name)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "type"),
            file=filename, name=name, qualified_name=name,
            kind="type", language="verilog",
            signature=f"typedef {name}",
            docstring="", line=ln, end_line=ln,
        ))

    # Fallback for simple typedefs: typedef logic [7:0] byte_t;
    for m in _VERILOG_TYPEDEF_SIMPLE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        if name not in typedef_names:
            typedef_names.add(name)
            ln = _line_of(m.start())
            symbols.append(Symbol(
                id=make_symbol_id(filename, name, "type"),
                file=filename, name=name, qualified_name=name,
                kind="type", language="verilog",
                signature=f"typedef {name}",
                docstring="", line=ln, end_line=ln,
            ))

    for m in _VERILOG_PARAM.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename, name=name, qualified_name=name,
            kind="constant", language="verilog",
            signature=f"parameter {name}",
            docstring="", line=ln, end_line=ln,
        ))

    for m in _VERILOG_DEFINE.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename, name=name, qualified_name=name,
            kind="constant", language="verilog",
            signature=f"`define {name}",
            docstring="", line=ln, end_line=ln,
        ))

    symbols.sort(key=lambda s: s.line)
    return symbols


# ---------------------------------------------------------------------------
# Pascal / Delphi / Object Pascal
# ---------------------------------------------------------------------------

def _parse_pascal_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Pascal/Delphi source and extract procedures, functions, types, and constants.

    Pascal tree-sitter grammar uses:
      defProc > declProc > identifier (with kProcedure/kFunction)
      declTypes > declType > identifier (with declClass/declRecord)
      declConsts > declConst > identifier
    """
    try:
        parser = get_parser("pascal")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types) -> "Optional[Any]":
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _member(node, parent: Symbol, name_node, kind: str) -> None:
        """One member of `parent`, both halves of its identity from `_member_of`."""
        name = _declared_name(name_node)
        if not name:
            return
        qualified, owner_id = _member_of(parent, name)
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified, kind),
            file=filename, name=name, qualified_name=qualified,
            kind=kind, language="pascal",
            signature=_text(node).split(";")[0].strip()[:120],
            docstring="",
            parent=owner_id,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
        ))

    def _dotted(node) -> list[str]:
        """`genericDot` chain -> name segments; a `genericTpl` keeps its name only."""
        if node.type == "identifier":
            return [_text(node)]
        if node.type == "genericTpl":
            ident = _first_child_of_type(node, "identifier")
            return [_text(ident)] if ident else []
        if node.type == "genericDot":
            out: list[str] = []
            for child in node.children:
                parse_budget.checkpoint()
                if child.type in ("identifier", "genericTpl", "genericDot"):
                    out.extend(_dotted(child))
            return out
        return []

    def _name_node(node) -> "Optional[Any]":
        """The node that names a declaration: a bare `identifier`, a generic
        `genericTpl` (`TBox<T>`, `F<T>`) or a qualified `genericDot` chain."""
        return _first_child_of_type(node, "identifier", "genericTpl", "genericDot")

    def _declared_name(name_node) -> Optional[str]:
        segments = _dotted(name_node) if name_node is not None else []
        return segments[-1] if segments else None

    # qualified name -> the container symbol, for an implementation body's owner.
    containers: dict[str, Symbol] = {}

    # ⚠⚠ #812: the walk threads the owner SYMBOL, not a scope string, and a
    # class body is READ: `declField` (N names) and `class var` are `field`,
    # a class-scoped `const` is `constant` (it was emitted BARE before, so
    # that id moves; named under PARSER_GENERATION), every `declProc` in the
    # body is `method`, `declProp` is `property`. A record is walked the same
    # way, and so is a `class helper for` / `record helper for` (`declHelper`)
    # and an `interface` / `dispinterface` (`declIntf`, #845). Only `declClass`
    # is a `class`; the rest keep `type`, the kind they had before their body
    # was read, so no container id moves. ⚠ Their MEMBERS can: a body the walk
    # did not enter was still walked with the ENCLOSING owner, so whatever
    # that walk emitted from inside it (members, under an enclosing type;
    # anything emitted with no owner) moves into the newly walked container.
    # ⚠⚠ #844/#846: a declaration's name is not always a direct `identifier`.
    # A generic type or routine wraps it in `genericTpl` (`TBox<T>`, whose
    # type parameters belong to the signature), and an implementation-section
    # `TAudit.RunIt` names itself with a `genericDot` chain. Every reader goes
    # through `_name_node`/`_declared_name`. A body is a `method` of the type
    # the chain names, sharing the declaration's qualified name and kind, so
    # the duplicate-id rule orders them `~1`/`~2`, the Objective-C
    # `@interface`/`@implementation` answer.
    def _walk(node, parent: Optional[Symbol] = None) -> None:
        if node.type == "defProc":
            decl = _first_child_of_type(node, "declProc")
            name_node = _name_node(decl) if decl else None
            segments = _dotted(name_node) if name_node is not None else []
            if len(segments) >= 2:
                name, owner = segments[-1], ".".join(segments[:-1])
                owner_sym = containers.get(owner)
                sig = _text(decl).split(";")[0].strip()
                symbols.append(Symbol(
                    id=make_symbol_id(filename, f"{owner}.{name}", "method"),
                    file=filename, name=name, qualified_name=f"{owner}.{name}",
                    kind="method", language="pascal",
                    signature=sig[:120],
                    docstring="",
                    parent=owner_sym.id if owner_sym is not None else None,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
            elif segments:
                name = segments[0]
                qualified, owner_id = _member_of(parent, name)
                sig = _text(decl).split(";")[0].strip()
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "function"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="function", language="pascal",
                    signature=sig[:120],
                    docstring="",
                    parent=owner_id,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
        elif node.type == "declType":
            name_node = _first_child_of_type(node, "identifier", "genericTpl")
            name = _declared_name(name_node)
            cls = _first_child_of_type(node, "declClass", "declRecord", "declHelper", "declIntf")
            if name:
                # A helper (`class helper for TA`) extends a type and is not one
                # of its own kind; it was `type` before its body was read, and
                # stays `type` so that id does not move.
                kind = "class" if cls is not None and cls.type == "declClass" else "type"
                qualified, owner_id = _member_of(parent, name)
                container = Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="pascal",
                    # The type parameters live here, not in the name: `TProc`
                    # and `TProc<T>` are both `TProc` (ordinal twins, as C#'s
                    # `Action`/`Action<T>` are) and this is what tells them apart.
                    signature=f"type {' '.join(_text(name_node).split())}",
                    docstring="",
                    parent=owner_id,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(container)
                containers[qualified] = container
                if cls:
                    for child in cls.children:
                        parse_budget.checkpoint()
                        _walk(child, container)
                    return
        elif node.type == "declConst":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                if parent is not None:
                    _member(node, parent, ident, "constant")
                    return
                name = _text(ident)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, name, "constant"),
                    file=filename, name=name, qualified_name=name,
                    kind="constant", language="pascal",
                    signature=_text(node).split(";")[0].strip()[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                ))
        elif parent is not None and node.type == "declField":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "identifier":
                    _member(node, parent, child, "field")
            return
        elif parent is not None and node.type == "declVar":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                _member(node, parent, ident, "field")
            return
        elif parent is not None and node.type == "declProc":
            ident = _first_child_of_type(node, "identifier", "genericTpl")
            if ident:
                _member(node, parent, ident, "method")
            return
        elif parent is not None and node.type == "declProp":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                _member(node, parent, ident, "property")
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# MATLAB / Octave
# ---------------------------------------------------------------------------

def _parse_matlab_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse MATLAB source and extract functions, classes, and methods.

    MATLAB tree-sitter grammar uses:
      function_definition > identifier (function name)
      function_definition > function_output (return values)
      function_definition > function_arguments (parameters)
      class_definition > identifier, methods > function_definition
    """
    try:
        parser = get_parser("matlab")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _property_kind(block) -> str:
        """`properties (Constant)` -> constant, `(Dependent)` -> property, else field (#811)."""
        attrs = _first_child_of_type(block, "attributes")
        names = set()
        if attrs is not None:
            for attr in attrs.children:
                parse_budget.checkpoint()
                if attr.type == "attribute":
                    ident = _first_child_of_type(attr, "identifier")
                    if ident is not None:
                        names.add(_text(ident))
        if "Constant" in names:
            return "constant"
        if "Dependent" in names:
            return "property"
        return "field"

    # ⚠⚠ #809/#811: the walk threads the owner SYMBOL, not a scope string, and
    # asks `_member_of` for both halves of a member's identity (#788's one
    # helper), so `parent` is populated and no qualified name moves. A
    # `properties` block's entries were never read; each is a `field`, or a
    # `constant` under the `Constant` attribute, or a `property` under
    # `Dependent` (MATLAB's accessor form, computed through `get.`).
    def _walk(node, parent: Optional[Symbol] = None) -> None:
        if node.type == "function_definition":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                sig_parts = ["function"]
                out = _first_child_of_type(node, "function_output")
                if out:
                    sig_parts.append(f"{_text(out)} =")
                sig_parts.append(name)
                args = _first_child_of_type(node, "function_arguments")
                if args:
                    sig_parts.append(_text(args))
                kind = "method" if parent is not None else "function"
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="matlab",
                    signature=" ".join(sig_parts)[:120],
                    docstring="",
                    parent=owner_id,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return  # Don't recurse into nested functions
        elif node.type == "properties" and parent is not None:
            kind = _property_kind(node)
            for prop in node.children:
                parse_budget.checkpoint()
                if prop.type != "property":
                    continue
                ident = _first_child_of_type(prop, "identifier")
                if ident is None:
                    continue
                pname = _text(ident)
                qualified, owner_id = _member_of(parent, pname)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=pname, qualified_name=qualified,
                    kind=kind, language="matlab",
                    signature=_text(prop).split("\n")[0].strip()[:120],
                    docstring="",
                    parent=owner_id,
                    line=prop.start_point[0] + 1,
                    end_line=prop.end_point[0] + 1,
                    byte_offset=prop.start_byte,
                    byte_length=prop.end_byte - prop.start_byte,
                    content_hash=compute_content_hash(source_bytes[prop.start_byte:prop.end_byte]),
                ))
            return
        elif node.type == "class_definition":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                container = Symbol(
                    id=make_symbol_id(filename, name, "class"),
                    file=filename, name=name, qualified_name=name,
                    kind="class", language="matlab",
                    signature=f"classdef {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(container)
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child, container)
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Ada
# ---------------------------------------------------------------------------

def _parse_ada_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Ada source and extract subprograms, packages, types, and constants.

    Ada tree-sitter grammar uses:
      subprogram_body > function_specification/procedure_specification > identifier
      package_body/package_declaration > identifier
      full_type_declaration > identifier
      object_declaration > identifier (for constants)
    """
    try:
        parser = get_parser("ada")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node, scope: str = "") -> None:
        name: Optional[str] = None
        kind: Optional[str] = None
        sig = ""

        if node.type == "subprogram_body":
            spec = _first_child_of_type(node, "function_specification", "procedure_specification")
            if spec:
                ident = _first_child_of_type(spec, "identifier")
                if ident:
                    name = _text(ident)
                    kind = "function"
                    sig = _text(spec)[:120]
        elif node.type in ("package_body", "package_declaration"):
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                kind = "class"
                sig = f"package {name}"
        elif node.type == "full_type_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                kind = "type"
                sig = f"type {name}"
        elif node.type == "object_declaration":
            has_constant = any(c.type == "constant" for c in node.children)
            if has_constant:
                ident = _first_child_of_type(node, "identifier")
                if ident:
                    name = _text(ident)
                    kind = "constant"
                    sig = _text(node).split(";")[0].strip()[:120]

        if name and kind:
            qualified = f"{scope}::{name}" if scope else name
            symbols.append(Symbol(
                id=make_symbol_id(filename, qualified, kind),
                file=filename, name=name, qualified_name=qualified,
                kind=kind, language="ada",
                signature=sig,
                docstring="",
                line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                byte_offset=node.start_byte,
                byte_length=node.end_byte - node.start_byte,
                content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
            ))
            new_scope = qualified if kind == "class" else scope
            for child in node.children:
                parse_budget.checkpoint()
                _walk(child, new_scope)
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# COBOL
# ---------------------------------------------------------------------------

_COBOL_PARAGRAPH = re.compile(
    r"^       (\S[\w-]+)\.\s*$", re.MULTILINE
)
_COBOL_SECTION = re.compile(
    r"^       (\S[\w-]+)\s+SECTION\.\s*$", re.MULTILINE | re.IGNORECASE
)
_COBOL_PROGRAM_ID = re.compile(
    r"PROGRAM-ID\.\s+(\S+)", re.IGNORECASE
)
_COBOL_DATA_ITEM = re.compile(
    r"^       01\s+(\S+)\s", re.MULTILINE
)


def _parse_cobol_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse COBOL source and extract paragraphs, sections, program-id, and 01-level data items.

    COBOL's tree-sitter grammar loses paragraph names in its AST, so we use
    regex extraction (similar to how the Verilog/VHDL parsers work).
    """
    source = source_bytes.decode("utf-8", errors="replace")
    symbols: list[Symbol] = []

    _line_of = _line_numbers(source)

    # Program ID
    m = _COBOL_PROGRAM_ID.search(source)
    if m:
        name = m.group(1).rstrip(".")
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "class"),
            file=filename, name=name, qualified_name=name,
            kind="class", language="cobol",
            signature=f"PROGRAM-ID. {name}",
            docstring="", line=ln, end_line=ln,
        ))

    # Sections
    for m in _COBOL_SECTION.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="cobol",
            signature=f"{name} SECTION.",
            docstring="", line=ln, end_line=ln,
        ))

    # Paragraphs (but skip division/section headers and reserved words)
    _COBOL_RESERVED = frozenset({
        "IDENTIFICATION", "ENVIRONMENT", "DATA", "PROCEDURE",
        "WORKING-STORAGE", "LINKAGE", "FILE", "SCREEN",
        "INPUT-OUTPUT", "CONFIGURATION", "LOCAL-STORAGE",
    })
    section_names = {m.group(1).upper() for m in _COBOL_SECTION.finditer(source)}
    for m in _COBOL_PARAGRAPH.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        upper = name.upper()
        if upper in _COBOL_RESERVED or upper.endswith("DIVISION") or upper.endswith("SECTION") or upper in section_names:
            continue
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "function"),
            file=filename, name=name, qualified_name=name,
            kind="function", language="cobol",
            signature=f"{name}.",
            docstring="", line=ln, end_line=ln,
        ))

    # 01-level data items
    for m in _COBOL_DATA_ITEM.finditer(source):
        parse_budget.checkpoint()
        name = m.group(1)
        if name.upper() == "FILLER":
            continue
        ln = _line_of(m.start())
        symbols.append(Symbol(
            id=make_symbol_id(filename, name, "constant"),
            file=filename, name=name, qualified_name=name,
            kind="constant", language="cobol",
            signature=f"01 {name}",
            docstring="", line=ln, end_line=ln,
        ))

    symbols.sort(key=lambda s: s.line)
    return symbols


# ---------------------------------------------------------------------------
# Common Lisp
# ---------------------------------------------------------------------------

def _parse_commonlisp_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Common Lisp source and extract defun, defmacro, defmethod,
    defclass, defstruct, defvar, defconstant, defparameter.

    Common Lisp's tree-sitter grammar uses:
      defun > defun_header > defun_keyword + sym_lit (for name)
      list_lit > sym_lit("defclass"/"defstruct"/...) + sym_lit(name)
    """
    try:
        parser = get_parser("commonlisp")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    _DEF_KEYWORDS = frozenset({
        "defclass", "defstruct", "defvar", "defconstant",
        "defparameter", "define-condition",
    })

    def _walk(node) -> None:
        if node.type == "defun":
            header = None
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "defun_header":
                    header = child
                    break
            if header:
                name_node = None
                for child in header.children:
                    parse_budget.checkpoint()
                    if child.type == "sym_lit" and name_node is None:
                        name_node = child
                if name_node:
                    name = _text(name_node)
                    sig = _text(header)[:120]
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, name, "function"),
                        file=filename, name=name, qualified_name=name,
                        kind="function", language="commonlisp",
                        signature=sig,
                        docstring="",
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    return

        elif node.type == "list_lit":
            children = [c for c in node.children if c.type not in ("(", ")", "quasiquote")]
            if len(children) >= 2 and children[0].type == "sym_lit":
                kw = _text(children[0]).lower()
                if kw in _DEF_KEYWORDS and children[1].type == "sym_lit":
                    name = _text(children[1])
                    if kw in ("defclass", "defstruct", "define-condition"):
                        kind = "class"
                    elif kw in ("defvar", "defconstant", "defparameter"):
                        kind = "constant"
                    else:
                        kind = "type"
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, name, kind),
                        file=filename, name=name, qualified_name=name,
                        kind=kind, language="commonlisp",
                        signature=f"({kw} {name})",
                        docstring="",
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Solidity
# ---------------------------------------------------------------------------

def _parse_solidity_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Solidity source and extract contracts, interfaces, libraries,
    functions, events, modifiers, structs, and enums.

    Solidity tree-sitter grammar uses:
      contract_declaration/interface_declaration/library_declaration > identifier
      function_definition/event_definition/modifier_definition > identifier
      struct_declaration/enum_declaration > identifier
    """
    try:
        parser = get_parser("solidity")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_identifier(node) -> "Optional[str]":
        for child in node.children:
            parse_budget.checkpoint()
            if child.type == "identifier":
                return _text(child)
        return None

    _CONTRACT_TYPES = {
        "contract_declaration": "class",
        "interface_declaration": "type",
        "library_declaration": "class",
    }
    _MEMBER_TYPES = {
        "function_definition": "function",
        "event_definition": "type",
        "modifier_definition": "function",
        "struct_declaration": "type",
        "enum_declaration": "type",
        # ⚠⚠ **`error_declaration`, NOT `error_definition` (#737).** This entry
        # read `error_definition` for its whole life and the Solidity grammar
        # has no such node kind, so the literal matched nothing, every custom
        # error was silently unextractable, and no test anywhere failed --
        # #722's shape (`HASKELL_SPEC` said `type_synon`, the grammar spells
        # `type_synomym`) in a second language. Verified against the compiled
        # grammar's own symbol table, not inferred from the node name, and
        # `test_the_grammar_spells_error_declaration_not_error_definition`
        # asserts both halves so a grammar that later adds the other spelling
        # forces a re-derivation instead of a quiet divergence.
        "error_declaration": "type",
        # #736. A constructor is callable, so `function` follows this file's own
        # convention for functions and modifiers.
        "constructor_definition": "function",
    }

    def _walk(node, parent: Optional[Symbol] = None) -> None:
        if node.type in _CONTRACT_TYPES:
            name = _first_identifier(node)
            if name:
                kind = _CONTRACT_TYPES[node.type]
                container = Symbol(
                    id=make_symbol_id(filename, name, kind),
                    file=filename, name=name, qualified_name=name,
                    kind=kind, language="solidity",
                    signature=f"{node.type.replace('_declaration', '').replace('_', ' ')} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(container)
                for child in node.children:
                    parse_budget.checkpoint()
                    if child.type == "contract_body":
                        for member in child.children:
                            parse_budget.checkpoint()
                            _walk(member, container)
                return

        if node.type in _MEMBER_TYPES:
            name = _first_identifier(node)
            # ⚠⚠ **A constructor has NO identifier to borrow (#736), so listing
            # the node type above is NOT sufficient** -- `_first_identifier`
            # returns None and the member is dropped in silence, which is the
            # trap: the map entry makes the fix look complete. The name is BUILT
            # here, the way C# operators, conversions and indexers were in #714
            # (`operator +`, `explicit operator string`, `this[]`).
            # `test_the_constructor_has_no_identifier_in_the_grammar` pins the
            # premise, so if the grammar ever names one we prefer its name.
            if name is None and node.type == "constructor_definition":
                name = "constructor"
            if name:
                kind = _MEMBER_TYPES[node.type]
                # #788: every `function_definition` was a `function`, including
                # the ones inside a contract. Solidity has had free functions
                # since 0.7.0, so the owner is the only thing that separates
                # them -- the question `_member_of` just answered, not a second
                # rule. ⚠ A modifier stays a `function`: it is not a method in
                # Solidity's own vocabulary, and moving it would re-id a
                # released language for a question nobody asked.
                if kind == "function" and parent is not None and node.type == "function_definition":
                    kind = "method"
                qualified, owner_id = _member_of(parent, name)
                sig_line = _text(node).split("{")[0].split(";")[0].strip()
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="solidity",
                    signature=sig_line[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
                return

        if node.type == "state_variable_declaration":
            name = _first_identifier(node)
            if name:
                qualified, owner_id = _member_of(parent, name)
                # ⚠ `uint tally = 0` is reassignable and was published as a
                # constant (#788). The rule lives in one place for every
                # language that asks it; this parser is custom and cannot reach
                # `_STATE_KIND_REFINERS`, so it asks the same function.
                kind = solidity_state_variable_kind(node) or "constant"
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="solidity",
                    signature=_text(node).split(";")[0].strip()[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    parent=owner_id,
                ))
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Zig
# ---------------------------------------------------------------------------

def _parse_zig_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Zig source and extract functions, structs, enums, unions, and constants.

    Zig tree-sitter grammar uses PascalCase node types:
      Decl > FnProto > IDENTIFIER + ParamDeclList
      Decl > VarDecl > IDENTIFIER (const/var)
      TestDecl > STRINGLITERALSINGLE
    pub keyword is a sibling preceding Decl.
    Structs/enums/unions appear as VarDecl with struct/enum/union expressions.
    """
    try:
        parser = get_parser("zig")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _is_type_expr(node) -> Optional[str]:
        """The container keyword of an ErrorUnionExpr that IS a container, else None.

        ⚠⚠ #841: asked of the GRAMMAR NODE, never the text. The first version
        asked whether the expression's text starts with `struct`, `enum` or
        `union`, so `packed struct`, `extern struct` and `extern union` (the
        qualifier starts the text) fell through to the plain-constant branch
        as bare constants with no members: a guard written against a spelling
        (09-01). The grammar spells every container
        `ContainerDecl > (packed|extern)? ContainerDeclType > <keyword>`, so
        a qualifier cannot re-open this. `opaque` is a container the same
        node spells and is answered too (a `type`; empty it has no members,
        with decls it owns them).
        """
        if node is None:
            return None
        # ErrorUnionExpr > SuffixExpr > ContainerDecl > ContainerDeclType > keyword
        suffix = _first_child_of_type(node, "SuffixExpr")
        decl = _first_child_of_type(suffix, "ContainerDecl") if suffix is not None else None
        decl_type = _first_child_of_type(decl, "ContainerDeclType") if decl is not None else None
        if decl_type is None:
            return None
        for child in decl_type.children:
            parse_budget.checkpoint()
            if child.type in ("struct", "enum", "union", "opaque"):
                return child.type
        return None

    def _container_qualifier(node) -> str:
        """`packed`/`extern` of a container expression, for the signature (review
        of #841: the ABI qualifier is the one fact a reader of an `extern
        struct` needs, and the fix had just learned to see it)."""
        suffix = _first_child_of_type(node, "SuffixExpr")
        decl = _first_child_of_type(suffix, "ContainerDecl") if suffix is not None else None
        if decl is None:
            return ""
        for child in decl.children:
            parse_budget.checkpoint()
            if child.type in ("packed", "extern"):
                return child.type
        return ""

    # ⚠⚠ #809/#811: the walk threads the owner SYMBOL, not a scope string, and
    # asks `_member_of` for both halves of a member's identity (#788's one
    # helper); a `fn` inside a container is a `method` (ids move, named under
    # PARSER_GENERATION); a struct's `ContainerField` and a container-level
    # `var` are `field`, a container-level `const` a `constant`. An enum's
    # variants are `ContainerField`s with no IDENTIFIER and are not indexed.
    def _walk(node, parent: Optional[Symbol] = None) -> None:
        if node.type == "ContainerField" and parent is not None:
            ident = _first_child_of_type(node, "IDENTIFIER")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "field"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="field", language="zig",
                    signature=_text(node).split("\n")[0].strip()[:120],
                    docstring="",
                    parent=owner_id,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
            return

        if node.type == "Decl":
            fn_proto = _first_child_of_type(node, "FnProto")
            var_decl = _first_child_of_type(node, "VarDecl")

            if fn_proto:
                ident = _first_child_of_type(fn_proto, "IDENTIFIER")
                if ident:
                    name = _text(ident)
                    qualified, owner_id = _member_of(parent, name)
                    kind = "method" if parent is not None else "function"
                    sig = _text(fn_proto)[:120]
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, qualified, kind),
                        file=filename, name=name, qualified_name=qualified,
                        kind=kind, language="zig",
                        signature=sig,
                        docstring="",
                        parent=owner_id,
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    return

            if var_decl:
                ident = _first_child_of_type(var_decl, "IDENTIFIER")
                if ident:
                    name = _text(ident)
                    qualified, owner_id = _member_of(parent, name)
                    # Check if it's a struct/enum/union definition
                    eq_found = False
                    for child in var_decl.children:
                        parse_budget.checkpoint()
                        if child.type == "=":
                            eq_found = True
                        elif eq_found and child.type == "ErrorUnionExpr":
                            type_kw = _is_type_expr(child)
                            if type_kw:
                                kind = "class" if type_kw == "struct" else "type"
                                qualifier = _container_qualifier(child)
                                qualifier = f"{qualifier} " if qualifier else ""
                                container = Symbol(
                                    id=make_symbol_id(filename, qualified, kind),
                                    file=filename, name=name, qualified_name=qualified,
                                    kind=kind, language="zig",
                                    signature=f"const {name} = {qualifier}{type_kw}",
                                    docstring="",
                                    parent=owner_id,
                                    line=node.start_point[0] + 1,
                                    end_line=node.end_point[0] + 1,
                                    byte_offset=node.start_byte,
                                    byte_length=node.end_byte - node.start_byte,
                                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                                )
                                symbols.append(container)
                                # Walk inside the struct/enum for nested decls
                                for sub in child.children:
                                    parse_budget.checkpoint()
                                    _walk(sub, container)
                                return
                            break
                    is_const = any(c.type == "const" for c in var_decl.children)
                    is_var = any(c.type == "var" for c in var_decl.children)
                    if is_const or (is_var and parent is not None):
                        kind = "constant" if is_const else "field"
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, kind),
                            file=filename, name=name, qualified_name=qualified,
                            kind=kind, language="zig",
                            signature=_text(var_decl).split("\n")[0].strip()[:120],
                            docstring="",
                            parent=owner_id,
                            line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                        ))
                        return

        elif node.type == "TestDecl":
            str_node = _first_child_of_type(node, "STRINGLITERALSINGLE")
            if str_node:
                name = _text(str_node).strip('"')
                symbols.append(Symbol(
                    id=make_symbol_id(filename, f"test:{name}", "function"),
                    file=filename, name=f"test \"{name}\"", qualified_name=f"test:{name}",
                    kind="function", language="zig",
                    signature=f"test \"{name}\"",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# PowerShell
# ---------------------------------------------------------------------------

def _parse_powershell_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse PowerShell source and extract functions, classes, enums, and class methods.

    PowerShell tree-sitter grammar uses:
      function_statement > function_name
      class_statement > simple_name, class_method_definition > simple_name
      enum_statement > simple_name
    """
    try:
        parser = get_parser("powershell")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node, scope: str = "") -> None:
        if node.type == "function_statement":
            name_node = _first_child_of_type(node, "function_name")
            if name_node:
                name = _text(name_node)
                qualified = f"{scope}.{name}" if scope else name
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "function"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="function", language="powershell",
                    signature=f"function {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        elif node.type == "class_statement":
            name_node = _first_child_of_type(node, "simple_name")
            if name_node:
                name = _text(name_node)
                container = Symbol(
                    id=make_symbol_id(filename, name, "class"),
                    file=filename, name=name, qualified_name=name,
                    kind="class", language="powershell",
                    signature=f"class {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                )
                symbols.append(container)
                # ⚠⚠ #809/#811: members ask `_member_of` for both halves of
                # their identity (#788's one helper), so `parent` is populated
                # and the qualified name is byte-identical to before. A
                # `class_property_definition` is a `field`: `static` and
                # `hidden` are lifetime and visibility, not immutability, and
                # PowerShell has no readonly class property. The `$` sigil is
                # not part of the name.
                for child in node.children:
                    parse_budget.checkpoint()
                    if child.type == "class_method_definition":
                        mname_node = _first_child_of_type(child, "simple_name")
                        if mname_node:
                            mname = _text(mname_node)
                            qualified, owner_id = _member_of(container, mname)
                            symbols.append(Symbol(
                                id=make_symbol_id(filename, qualified, "method"),
                                file=filename, name=mname, qualified_name=qualified,
                                kind="method", language="powershell",
                                signature=_text(child).split("{")[0].strip()[:120],
                                docstring="",
                                parent=owner_id,
                                line=child.start_point[0] + 1,
                                end_line=child.end_point[0] + 1,
                                byte_offset=child.start_byte,
                                byte_length=child.end_byte - child.start_byte,
                                content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                            ))
                    elif child.type == "class_property_definition":
                        var_node = _first_child_of_type(child, "variable")
                        if var_node:
                            pname = _text(var_node).lstrip("$")
                            qualified, owner_id = _member_of(container, pname)
                            symbols.append(Symbol(
                                id=make_symbol_id(filename, qualified, "field"),
                                file=filename, name=pname, qualified_name=qualified,
                                kind="field", language="powershell",
                                signature=_text(child).split("\n")[0].strip()[:120],
                                docstring="",
                                parent=owner_id,
                                line=child.start_point[0] + 1,
                                end_line=child.end_point[0] + 1,
                                byte_offset=child.start_byte,
                                byte_length=child.end_byte - child.start_byte,
                                content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                            ))
                return

        elif node.type == "enum_statement":
            name_node = _first_child_of_type(node, "simple_name")
            if name_node:
                name = _text(name_node)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, name, "type"),
                    file=filename, name=name, qualified_name=name,
                    kind="type", language="powershell",
                    signature=f"enum {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Apex (Salesforce)
# ---------------------------------------------------------------------------

def _parse_apex_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse Apex source and extract classes, interfaces, enums, methods, and triggers.

    Apex tree-sitter grammar is Java-like:
      class_declaration > identifier, method_declaration > identifier
      interface_declaration > identifier, enum_declaration > identifier
      trigger_declaration > identifier
    """
    try:
        parser = get_parser("apex")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    _CLASS_TYPES = {"class_declaration": "class", "interface_declaration": "type", "enum_declaration": "type"}

    def _annotations(node) -> list[str]:
        """(L-453) `@AuraEnabled(cacheable=true)`: the `annotation` nodes in
        the declaration's own `modifiers`, as the grammar spells them."""
        mods = _first_child_of_type(node, "modifiers")
        if mods is None:
            return []
        out = []
        for child in mods.children:
            parse_budget.checkpoint()
            if child.type == "annotation":
                out.append(_text(child).strip())
        return out

    def _walk(node, parent: Optional[Symbol] = None) -> None:
        if node.type in _CLASS_TYPES:
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                kind = _CLASS_TYPES[node.type]
                qualified, owner_id = _member_of(parent, name)
                container = Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="apex",
                    signature=f"{node.type.replace('_declaration', '').replace('_', ' ')} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                    decorators=_annotations(node),
                )
                symbols.append(container)
                body = _first_child_of_type(node, "class_body", "interface_body", "enum_body")
                if body:
                    for child in body.children:
                        parse_budget.checkpoint()
                        _walk(child, container)
                return

        elif node.type == "method_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                sig = _text(node).split("{")[0].strip()[:120]
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "method"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="method", language="apex",
                    parent=owner_id,
                    decorators=_annotations(node),
                    signature=sig,
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        elif node.type == "field_declaration":
            # #774: a class's state was never extracted at all. Every
            # `variable_declarator` is one member -- `Integer a = 1, b = 2;`
            # declares two, and reading only the first would index half a line.
            kind = apex_member_kind(node) or "field"
            for declarator in node.children:
                parse_budget.checkpoint()
                if declarator.type != "variable_declarator":
                    continue
                ident = _first_child_of_type(declarator, "identifier")
                if not ident:
                    continue
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="apex",
                    decorators=_annotations(node),
                    signature=_text(node).split("{")[0].split(";")[0].strip()[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
            return

        elif node.type == "trigger_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                sig = _text(node).split("{")[0].strip()[:120]
                symbols.append(Symbol(
                    id=make_symbol_id(filename, name, "function"),
                    file=filename, name=name, qualified_name=name,
                    kind="function", language="apex",
                    signature=sig,
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# OCaml
# ---------------------------------------------------------------------------

def _parse_ocaml_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Parse OCaml source and extract let bindings, types, modules, and classes.

    OCaml tree-sitter grammar uses:
      value_definition > let_binding > value_name (for functions/values)
      type_definition > type_binding > type_constructor (for types)
      module_definition > module_binding > module_name (for modules)
      class_definition > class_binding > class_name (for classes)
    """
    try:
        parser = get_parser("ocaml")
    except Exception:
        return []

    tree = parser.parse(source_bytes)
    source = ByteSlicedSource(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source[node.start_byte:node.end_byte]

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node, scope: str = "") -> None:
        if node.type == "value_definition":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "let_binding":
                    name_node = _first_child_of_type(child, "value_name")
                    if name_node:
                        name = _text(name_node)
                        qualified = f"{scope}.{name}" if scope else name
                        has_params = any(c.type == "parameter" for c in child.children)
                        kind = "function" if has_params else "constant"
                        sig = _text(child).split("\n")[0].strip()[:120]
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, kind),
                            file=filename, name=name, qualified_name=qualified,
                            kind=kind, language="ocaml",
                            signature=f"let {sig}",
                            docstring="",
                            line=child.start_point[0] + 1,
                            end_line=child.end_point[0] + 1,
                            byte_offset=child.start_byte,
                            byte_length=child.end_byte - child.start_byte,
                            content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                        ))
            return

        elif node.type == "type_definition":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "type_binding":
                    tc = _first_child_of_type(child, "type_constructor")
                    if tc:
                        name = _text(tc)
                        qualified = f"{scope}.{name}" if scope else name
                        sig_text = _text(child).split("\n")[0].strip()[:120]
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, "type"),
                            file=filename, name=name, qualified_name=qualified,
                            kind="type", language="ocaml",
                            signature=f"type {sig_text}",
                            docstring="",
                            line=child.start_point[0] + 1,
                            end_line=child.end_point[0] + 1,
                            byte_offset=child.start_byte,
                            byte_length=child.end_byte - child.start_byte,
                            content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                        ))
            return

        elif node.type == "module_definition":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "module_binding":
                    mn = _first_child_of_type(child, "module_name")
                    if mn:
                        name = _text(mn)
                        qualified = f"{scope}.{name}" if scope else name
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, "class"),
                            file=filename, name=name, qualified_name=qualified,
                            kind="class", language="ocaml",
                            signature=f"module {name}",
                            docstring="",
                            line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                            byte_offset=node.start_byte,
                            byte_length=node.end_byte - node.start_byte,
                            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                        ))
                        # Walk inside the module for nested definitions
                        for sub in child.children:
                            parse_budget.checkpoint()
                            if sub.type == "structure":
                                for inner in sub.children:
                                    parse_budget.checkpoint()
                                    _walk(inner, qualified)
                        return

        elif node.type == "class_definition":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "class_binding":
                    cn = _first_child_of_type(child, "class_name")
                    if cn:
                        name = _text(cn)
                        qualified = f"{scope}.{name}" if scope else name
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, "class"),
                            file=filename, name=name, qualified_name=qualified,
                            kind="class", language="ocaml",
                            signature=f"class {name}",
                            docstring="",
                            line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                            byte_offset=node.start_byte,
                            byte_length=node.end_byte - node.start_byte,
                            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                        ))
                        return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# F# custom parser
# ---------------------------------------------------------------------------

#: The declarations a `let` chain's `and` may follow: a `let` ...
_FS_LET_DECLARATIONS = frozenset({"declaration_expression", "function_or_value_defn"})
#: ... and every other declaration that ends a chain before it.
_FS_OTHER_DECLARATIONS = frozenset({
    "type_definition", "anon_type_defn", "record_type_defn", "union_type_defn",
    "enum_type_defn", "delegate_type_defn", "interface_type_defn",
    "type_abbrev_defn", "type_declaration", "module_defn", "module_abbrev",
    "import_decl", "exception_definition", "member_defn", "additional_constr_defn",
    "class_inherits_decl", "compiler_directive_decl", "fsi_directive_decl",
    "value_declaration", "member_signature",
})
#: Keywords that OPEN a declaration, counted where they start even when the
#: grammar could not build the declaration around them: a `type` stranded
#: in an `ERROR` still ends the `let` chain before it (review round 3).
_FS_DECLARATION_KEYWORDS = frozenset({
    "type", "module", "namespace", "open", "exception", "member", "abstract",
    "override", "default", "val", "new", "inherit",
})


def _fs_line_indent(source_bytes: bytes, offset: int) -> int:
    """Indentation of the line holding `offset`, in bytes."""
    line_start = source_bytes.rfind(b"\n", 0, offset) + 1
    line = source_bytes[line_start:offset + 1]
    return len(line) - len(line.lstrip(b" \t"))


def _fs_and_continues_let(source_bytes: bytes, start: int, declarations: list) -> bool:
    """Does the `and` at `start` continue a `let` chain (#856)? It does when
    the LAST declaration the ORIGINAL tree closes before it is a `let` whose
    line is indented to the `and`'s column (F#'s offside rule).
    ⚠⚠ Asked of the TREE, never of text lines. Three review rounds each
    found a line spelling (a `let` in a `(* ... *)`, `[<Attr>] type A` on
    one line, `*) type A` closing a comment) that a line scan misread, and
    each made a `#if`-split `type` chain `constant`s; the tree already
    knows which declaration each of them is.
    `declarations` is `(position, line_indent, is_let)` from
    `_fs_spilled_and_offsets`: a declaration node at its END, an opening
    keyword (`let`, `type`, ...) at its START."""
    line_start = source_bytes.rfind(b"\n", 0, start) + 1
    if source_bytes[line_start:start].strip(b" \t"):
        return False
    column = start - line_start
    before = [d for d in declarations if d[0] <= start]
    if not before:
        return False
    last = max(d[0] for d in before)
    return any(is_let for end, indent, is_let in before if end == last and indent == column)


def _fs_is_spilled_and(node) -> bool:
    """An `and` the grammar could not read as a chain: an IDENTIFIER spelled
    `and` (a keyword is never an identifier, so only a module-level chain
    spilled into an `infix_expression` makes one) or an `'and'` token
    directly under an `ERROR` (the same chain in a type body)."""
    if node.type == "identifier":
        return node.text == b"and"
    return node.type == "and" and not node.is_named and node.parent is not None and node.parent.type == "ERROR"


def _fs_spilled_and_offsets(root, source_bytes: bytes) -> list[int]:
    """Start bytes of every spilled `and` (`_fs_is_spilled_and`) that
    continues a `let` (`_fs_and_continues_let`), for #856's re-parse. A clean
    `and` (`let rec`, a `type` chain, `with get ... and set`) is neither."""
    declarations: list[tuple[int, int, bool]] = []
    spilled: list[int] = []
    stack = [root]
    while stack:
        parse_budget.checkpoint()
        node = stack.pop()
        if node.type in _FS_LET_DECLARATIONS or node.type in _FS_OTHER_DECLARATIONS:
            declarations.append((
                node.end_byte,
                _fs_line_indent(source_bytes, node.start_byte),
                node.type in _FS_LET_DECLARATIONS,
            ))
        elif not node.is_named and (node.type == "let" or node.type in _FS_DECLARATION_KEYWORDS):
            declarations.append((
                node.start_byte,
                _fs_line_indent(source_bytes, node.start_byte),
                node.type == "let",
            ))
        elif _fs_is_spilled_and(node):
            spilled.append(node.start_byte)
        stack.extend(node.children)
    return [s for s in spilled if _fs_and_continues_let(source_bytes, s, declarations)]


def _parse_fsharp_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from F# source code using tree-sitter."""
    parser = get_parser("fsharp")
    tree = parser.parse(source_bytes)
    # ⚠⚠ #856: tree-sitter-fsharp 0.3.12 (the newest release) cannot parse a
    # non-`rec` `let ... and ...` chain, valid F# (`rec` is optional). Re-parse with
    # each spilled `and` spelled `let`: the same three bytes, so every offset
    # holds and the tree is read against the ORIGINAL bytes (`_text` below
    # slices `source_bytes`, never `node.text`). Kept only when the rewrite
    # adds no error; equal errors are kept, so broken code around a spilled
    # `and` may still bind it (`let a = / and b = 2` gives `b`).
    # A file with no `and` bytes cannot spill one; skip the walk (it costs
    # ~0.04 s on an 88 KB file, and runs on every F# file otherwise).
    spilled = _fs_spilled_and_offsets(tree.root_node, source_bytes) if b"and" in source_bytes else []
    if spilled:
        rewritten = bytearray(source_bytes)
        for start in spilled:
            parse_budget.checkpoint()
            rewritten[start:start + 3] = b"let"
        retry = parser.parse(bytes(rewritten))
        if _count_error_nodes(retry.root_node) <= _count_error_nodes(tree.root_node):
            tree = retry
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node, scope: str = ""):
        parse_budget.checkpoint()
        if node.type == "module_defn":
            # module MyModule = ...
            ident = _first_child_of_type(node, "identifier")
            if ident:
                mod_name = _text(ident)
                qualified = f"{scope}.{mod_name}" if scope else mod_name
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "class"),
                    file=filename, name=mod_name, qualified_name=qualified,
                    kind="class", language="fsharp",
                    signature=f"module {mod_name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                for child in node.children:
                    parse_budget.checkpoint()
                    _walk(child, qualified)
                return

        elif node.type == "declaration_expression":
            fovd = _first_child_of_type(node, "function_or_value_defn")
            if fovd:
                _walk(fovd, scope)
                return

        elif node.type == "function_or_value_defn":
            # #824: EVERY binding of a `let rec ... and ...` chain, not the
            # first. No node addresses one binding alone (its left and body
            # are siblings of the defn), so every binding records the whole
            # defn: the rule (#826's shared multi-name spec), never a
            # synthesised range (#414).
            for left in _fs_binding_lefts(node):
                parse_budget.checkpoint()
                if left.type == "function_declaration_left":
                    ident = _first_child_of_type(left, "identifier")
                    if not ident:
                        continue
                    name = _text(ident)
                    qualified = f"{scope}.{name}" if scope else name
                    sig = _fs_function_signature(node, left, name)
                    kind = "function"
                else:
                    ip = _first_child_of_type(left, "identifier_pattern")
                    if not ip:
                        continue
                    applied = _fs_applied_name(ip)
                    if applied is not None:
                        name = _text(applied)
                        sig = f"let {_text(ip)}"
                        kind = "function"
                    else:
                        name = _text(ip)
                        sig = f"let {name}"
                        kind = "constant"
                    qualified = f"{scope}.{name}" if scope else name
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="fsharp",
                    signature=sig,
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
            return

        elif node.type == "type_definition":
            # #824: EVERY definition of a `type ... and ...` chain, not the
            # first. Span: the whole `type_definition` (keyword included,
            # byte-identical to before) when it holds one definition, the
            # definition node when it holds several (#837's rule: the widest
            # node addressing the name alone).
            defns = _fs_defn_nodes(node)
            for td in defns:
                parse_budget.checkpoint()
                ident = _first_child_of_type(td, "type_name", "identifier")
                if not ident:
                    continue
                span = node if len(defns) == 1 else td
                name = _text(ident)
                # #848: `type internal X` puts the access modifier INSIDE
                # `type_name`, so the name was `internal X`. Read from the
                # first child after it (a generic suffix is L-12's, kept).
                if ident.type == "type_name":
                    rest = [c for c in ident.children if c.type != "access_modifier"]
                    if rest:
                        name = source_bytes[rest[0].start_byte:ident.end_byte].decode("utf-8", "replace")
                qualified = f"{scope}.{name}" if scope else name
                sig_text = _text(span).split("\n")[0].strip()[:120]
                container = Symbol(
                    id=make_symbol_id(filename, qualified, "type"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="type", language="fsharp",
                    signature=sig_text,
                    docstring="",
                    line=span.start_point[0] + 1,
                    end_line=span.end_point[0] + 1,
                    byte_offset=span.start_byte,
                    byte_length=span.end_byte - span.start_byte,
                    content_hash=compute_content_hash(source_bytes[span.start_byte:span.end_byte]),
                )
                symbols.append(container)
                _walk_members(td, container)
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    #: The definition node types a `type_definition` chains with `and`.
    #: ⚠ #845: `interface ... end` is `interface_type_defn` and `delegate of`
    #: is `delegate_type_defn`; neither was listed, so such a type indexed
    #: as NOTHING, not even its name (the grammar's other spelling of the
    #: reported interface type).
    #: ⚠ #848: the pinned grammar spells a bodiless `type X` (a unit of
    #: measure, `[<Measure>] type kg`, or a signature file's opaque type) as
    #: `type_declaration`; the pack's grammar could not parse it at all.
    _FS_DEFN_TYPES = ("record_type_defn", "union_type_defn", "type_abbrev_defn",
                      "enum_type_defn", "class_type_defn", "anon_type_defn",
                      "interface_type_defn", "delegate_type_defn", "type_declaration")

    def _fs_defn_nodes(type_definition) -> list:
        """Every definition of a `type A = ... and B = ...` chain (#824).

        ⚠ A `type_definition` the grammar could not parse yields its FIRST
        definition only: tree-sitter-fsharp error-recovers a non-`rec`
        `let ... and ...` chain in a type body into a second `anon_type_defn`
        named after the binding, and emitting it published a fabricated type
        owning a real member (review of #824). UNKNOWN is not a chain.
        """
        defns = [c for c in type_definition.children if c.type in _FS_DEFN_TYPES]
        if type_definition.has_error and defns:
            return defns[:1]
        return defns

    def _fs_binding_lefts(defn) -> list:
        """Every `function_declaration_left`/`value_declaration_left` of a
        `let [rec] ... and ...` chain, in source order (#824)."""
        return [
            c for c in defn.children
            if c.type in ("function_declaration_left", "value_declaration_left")
        ]

    def _fs_applied_name(ip):
        """The function name of a `value_declaration_left` that is a function (#848).

        ⚠ tree-sitter-fsharp 0.3.12 parses a function with a return-type
        annotation (`let g (y: int) : int = y`, `let g y : int = y`) as a
        VALUE whose pattern is the name applied to its arguments:
        `identifier_pattern > long_identifier_or_op + typed_pattern`. Read as
        a value, the whole pattern text became a `constant`'s name. A plain
        `let x : int = 1` has the name alone and stays a value.
        """
        named = ip.named_children
        if len(named) >= 2 and named[0].type == "long_identifier_or_op":
            return named[0]
        return None

    def _fs_function_signature(defn, left, name: str) -> str:
        """`let <name> <args>[ : <return type>]` for ONE left of a defn.

        ⚠ The return-type scan is scoped to the children between this left
        and the next one: scanning the whole defn appended the FIRST `: T`
        in a chain to every earlier unannotated function (review of #824,
        `f` read `let f x : int` with `g`'s annotation).
        """
        sig = f"let {name}"
        args = _first_child_of_type(left, "argument_patterns")
        if args:
            sig += f" {_text(args)}"
        children = defn.children
        start = next((i for i, c in enumerate(children) if c is left or c.id == left.id), None)
        if start is None:
            return sig
        for i in range(start + 1, len(children)):
            parse_budget.checkpoint()
            child = children[i]
            if child.type in ("function_declaration_left", "value_declaration_left"):
                break
            if child.type == ":" and i + 1 < len(children):
                rt = children[i + 1]
                if rt.type in ("simple_type", "type"):
                    sig += f" : {_text(rt)}"
                break
        return sig

    def _member(node, owner: Symbol, name: str, kind: str, signature: Optional[str] = None) -> None:
        qualified, owner_id = _member_of(owner, name)
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified, kind),
            file=filename, name=name, qualified_name=qualified,
            kind=kind, language="fsharp",
            signature=(signature if signature is not None else _text(node).split("\n")[0].strip())[:120],
            docstring="",
            parent=owner_id,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
        ))

    def _member_defn(el, owner: Symbol) -> None:
        """One `member_defn`: a concrete member, an abstract slot, or a
        secondary constructor. Shared by the type body and an `interface ...
        with` block, so the two cannot read members differently."""
        # #845: `abstract [member] Name : T` is `abstract + member_signature`;
        # an argument list in the signature (`arguments_spec`, i.e. an arrow)
        # makes it a `method`, as #812's rule does for a concrete member.
        ms = _first_child_of_type(el, "member_signature")
        if ms is not None:
            ident = _first_child_of_type(ms, "identifier")
            if ident is None:
                return
            # An accessor (`with get`, `with get, set`) makes it a property
            # even with an argument list: `abstract Item : int -> string with
            # get` is an indexer, and its `default ... with get(i)` reads as a
            # property, so the slot must too or the two are not twins.
            spec = _first_child_of_type(ms, "curried_spec")
            has_args = spec is not None and _first_child_of_type(spec, "arguments_spec") is not None
            accessor = _first_child_of_type(ms, "with") is not None
            _member(el, owner, _text(ident), "method" if has_args and not accessor else "property")
            return
        # #845: `new(...) = ...` is a constructor, named after its type as
        # C#, Java and PowerShell constructors index (`C.C`).
        if _first_child_of_type(el, "additional_constr_defn") is not None:
            _member(el, owner, owner.name, "method")
            return
        mpd = _first_child_of_type(el, "method_or_prop_defn")
        poi = _first_child_of_type(mpd if mpd is not None else el, "property_or_ident")
        if poi is None:
            return
        idents = [c for c in poi.children if c.type == "identifier"]
        if not idents:
            return
        name = _text(idents[-1])
        if mpd is not None and name == "val":
            # `static member val Total = 0`: the pack's grammar took `val`
            # as the name and bound `Total` as `args` (review of #812), and
            # spilled every later member (#848, fixed by the pinned grammar
            # wheel, which parses the line). Kept for that shape: name the
            # property.
            # The LAST pattern: an accessibility modifier between
            # `val` and the name (`val private Count`) arrives as a
            # pattern of its own, ahead of the name (review, round 3).
            # A type annotation wraps the name in `typed_pattern`
            # (round 4), so the last pattern is read through it.
            pats = []
            for c in mpd.children:
                parse_budget.checkpoint()
                if c.type == "identifier_pattern":
                    pats.append(c)
                elif c.type == "typed_pattern":
                    pats.extend(g for g in c.children if g.type == "identifier_pattern")
            if not pats:
                return
            _member(el, owner, _text(pats[-1]), "property")
            return
        if mpd is not None and mpd.child_by_field_name("args") is not None:
            kind = "method"
        else:
            kind = "property"
        _member(el, owner, name, kind)

    # ⚠⚠ #812: a type's body is READ, each member owned through `_member_of`.
    # `let mutable` is `field`, `let` is `constant`, a `let`-bound function is
    # `method` (a private method, which is how it compiles); `member x.M(args)`
    # is `method`; `with get`, `member val` and an argument-less `member` or
    # `static member` are `property` (a member with no parameter list IS a
    # property in F#). The `mutable` marker is an unnamed token, so it is read
    # by node type, never by text.
    # ⚠⚠ #845: an `abstract` slot, a `new()` constructor and the members of an
    # `interface ... with` block (owned by the enclosing type) are read too;
    # the old walk emitted nothing from any of them, so nothing moves by
    # scope, but a slot and its `default` become ordinal twins (`~1`/`~2`).
    def _walk_members(td, owner: Symbol) -> None:
        for tee in td.children:
            # #845: an `interface ... end` / `struct ... end` body puts its
            # `member_defn`s directly under the definition, with no
            # `type_extension_elements` around them.
            parse_budget.checkpoint()
            if tee.type == "member_defn":
                _member_defn(tee, owner)
                continue
            if tee.type != "type_extension_elements":
                continue
            for el in tee.children:
                parse_budget.checkpoint()
                if el.type == "member_defn":
                    # `static let [mutable] x = ...` sits under member_defn >
                    # value_declaration > function_or_value_defn (review of
                    # #812); static state is the #809/#811 shape, same kinds.
                    vd = _first_child_of_type(el, "value_declaration")
                    if vd is not None:
                        el = _first_child_of_type(vd, "function_or_value_defn") or el
                if el.type == "function_or_value_defn":
                    # #824: every left of a `let rec ... and` chain in a body.
                    # In a chain each member's signature is its OWN left
                    # (review: the defn's first line names the first binding);
                    # a single left keeps the line it always had.
                    lefts = _fs_binding_lefts(el)
                    for left in lefts:
                        parse_budget.checkpoint()
                        sig = f"let {_text(left)}" if len(lefts) > 1 else None
                        if left.type == "function_declaration_left":
                            ident = _first_child_of_type(left, "identifier")
                            if ident is not None:
                                if len(lefts) > 1:
                                    # The same signature the module-level branch
                                    # builds, return type included (review).
                                    sig = _fs_function_signature(el, left, _text(ident))
                                _member(el, owner, _text(ident), "method", sig)
                        else:
                            ip = _first_child_of_type(left, "identifier_pattern")
                            applied = _fs_applied_name(ip) if ip is not None else None
                            if applied is not None:
                                _member(el, owner, _text(applied), "method",
                                        f"let {_text(ip)}" if len(lefts) > 1 else None)
                            elif ip is not None:
                                mutable = any(c.type == "mutable" for c in left.children)
                                _member(el, owner, _text(ip), "field" if mutable else "constant", sig)
                elif el.type == "member_defn":
                    _member_defn(el, owner)
                elif el.type == "interface_implementation":
                    for impl in el.children:
                        parse_budget.checkpoint()
                        if impl.type == "member_defn":
                            _member_defn(impl, owner)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Clojure custom parser
# ---------------------------------------------------------------------------

# Forms that define named symbols
_CLOJURE_DEF_FORMS = {
    "defn": "function",
    "defn-": "function",
    "defmacro": "function",
    "defmulti": "function",
    "defmethod": "function",
    "def": "constant",
    "defonce": "constant",
    "defprotocol": "type",
    "defrecord": "type",
    "deftype": "type",
    "definterface": "type",
    "defstruct": "type",
}


def _parse_clojure_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Clojure source code using tree-sitter."""
    parser = get_parser("clojure")
    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []
    state = {"ns": ""}  # mutable container so ns persists across siblings

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _walk(node):
        if node.type == "list_lit":
            children = [c for c in node.children if c.is_named]
            if len(children) >= 2 and children[0].type == "sym_lit":
                form = _text(children[0])
                # Handle ns declaration
                if form == "ns" and children[1].type == "sym_lit":
                    state["ns"] = _text(children[1])
                    return
                # Handle def forms
                ns = state["ns"]
                if form in _CLOJURE_DEF_FORMS and children[1].type == "sym_lit":
                    name = _text(children[1])
                    kind = _CLOJURE_DEF_FORMS[form]
                    qualified = f"{ns}/{name}" if ns else name
                    sig_parts = [f"({form} {name}"]
                    # Add parameter vector for functions
                    if kind == "function" and len(children) > 2:
                        for c in children[2:]:
                            parse_budget.checkpoint()
                            if c.type == "vec_lit":
                                sig_parts.append(f" {_text(c)}")
                                break
                    sig_parts.append(")")
                    sig = "".join(sig_parts)[:120]
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, qualified, kind),
                        file=filename, name=name, qualified_name=qualified,
                        kind=kind, language="clojure",
                        signature=sig,
                        docstring="",
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Emacs Lisp custom parser
# ---------------------------------------------------------------------------

def _parse_elisp_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Emacs Lisp source code using tree-sitter."""
    parser = get_parser("elisp")
    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node):
        if node.type == "function_definition":
            # (defun NAME (ARGS) ...)
            sym = _first_child_of_type(node, "symbol")
            if sym:
                name = _text(sym)
                params = _first_child_of_type(node, "list")
                sig = f"(defun {name}"
                if params:
                    sig += f" {_text(params)}"
                sig += ")"
                # Check for docstring (string node after params)
                docstring = ""
                found_params = False
                for child in node.children:
                    parse_budget.checkpoint()
                    if child.type == "list":
                        found_params = True
                    elif found_params and child.type == "string":
                        docstring = _text(child).strip('"')
                        break
                symbols.append(Symbol(
                    id=make_symbol_id(filename, name, "function"),
                    file=filename, name=name, qualified_name=name,
                    kind="function", language="elisp",
                    signature=sig[:120],
                    docstring=docstring,
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        elif node.type == "macro_definition":
            # (defmacro NAME (ARGS) ...)
            sym = _first_child_of_type(node, "symbol")
            if sym:
                name = _text(sym)
                params = _first_child_of_type(node, "list")
                sig = f"(defmacro {name}"
                if params:
                    sig += f" {_text(params)}"
                sig += ")"
                symbols.append(Symbol(
                    id=make_symbol_id(filename, name, "function"),
                    file=filename, name=name, qualified_name=name,
                    kind="function", language="elisp",
                    signature=sig[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                return

        elif node.type == "special_form":
            # (defvar NAME ...) or (defconst NAME ...) or (defcustom NAME ...)
            children = list(node.children)
            for child in children:
                parse_budget.checkpoint()
                if child.type in ("defvar", "defconst", "defcustom"):
                    sym = _first_child_of_type(node, "symbol")
                    if sym:
                        name = _text(sym)
                        form = child.type
                        sig = f"({form} {name})"
                        # Check for docstring
                        docstring = ""
                        for c in children:
                            parse_budget.checkpoint()
                            if c.type == "string":
                                docstring = _text(c).strip('"')
                                break
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, name, "constant"),
                            file=filename, name=name, qualified_name=name,
                            kind="constant", language="elisp",
                            signature=sig,
                            docstring=docstring,
                            line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                            byte_offset=node.start_byte,
                            byte_length=node.end_byte - node.start_byte,
                            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                        ))
                    return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Nim custom parser
# ---------------------------------------------------------------------------

def _parse_nim_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Nim source code using tree-sitter."""
    parser = get_parser("nim")
    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    # ⚠⚠ #843: THE ONE READER of a Nim declared name, for routines, types and
    # object fields alike. The grammar's `name` field holds the name wrapped in
    # up to two layers: `exported_symbol` (the `*` export marker) and
    # `accent_quoted` (a backticked name: an operator ``proc `+`*`` or a
    # keyword used as a name, ``Node.`type`*``). Each reader used to spell its
    # own subset -- the routines asked for a bare `identifier` and skipped every
    # exported routine and operator, the fields unwrapped the marker but dropped
    # a backticked one and kept the backticks on a plain one, and the type
    # section read the node TEXT, which carries a generic's `[T]` -- so the
    # rule lives here and a fourth reader inherits it. The backticks are quoting
    # syntax, not part of the name. `None` means no name could be read.
    def _declared_name(name_node) -> Optional[str]:
        if name_node is not None and name_node.type == "exported_symbol":
            name_node = _first_child_of_type(name_node, "identifier", "accent_quoted")
        if name_node is None:
            return None
        if name_node.type == "accent_quoted":
            return _text(name_node).strip("`").strip() or None
        if name_node.type == "identifier":
            return _text(name_node) or None
        return None

    # ⚠⚠ #812: an `object`'s fields are READ and owned through `_member_of`:
    # every `symbol_declaration` under the object's `field_declaration`s and
    # a `case` variant's discriminator, in every branch, behind `ref`/`ptr`,
    # with the export marker `*` stripped (the name sits under
    # `exported_symbol`). A `proc` taking the type as its first parameter
    # stays a module-level `function`: UFCS is call syntax, not membership.
    def _object_fields(type_decl, owner: Symbol) -> None:
        obj = _first_child_of_type(type_decl, "object_declaration")
        if obj is None:
            # `ref object` is `ref_type`; `ptr object` is `pointer_type` (review
            # of #812 caught `ptr_type`, a spelling the grammar never emits).
            wrapper = _first_child_of_type(type_decl, "ref_type", "pointer_type")
            if wrapper is not None:
                obj = _first_child_of_type(wrapper, "object_declaration")
        if obj is None:
            return

        def _field(decl, name: str) -> None:
            qualified, owner_id = _member_of(owner, name)
            symbols.append(Symbol(
                id=make_symbol_id(filename, qualified, "field"),
                file=filename, name=name, qualified_name=qualified,
                kind="field", language="nim",
                signature=_text(decl).split("\n")[0].strip()[:120],
                docstring="",
                parent=owner_id,
                line=decl.start_point[0] + 1,
                end_line=decl.end_point[0] + 1,
                byte_offset=decl.start_byte,
                byte_length=decl.end_byte - decl.start_byte,
                content_hash=compute_content_hash(source_bytes[decl.start_byte:decl.end_byte]),
            ))

        def _visit(n) -> None:
            if n.type in ("field_declaration", "variant_discriminator_declaration"):
                sdl = _first_child_of_type(n, "symbol_declaration_list")
                for sd in (sdl.children if sdl is not None else ()):
                    parse_budget.checkpoint()
                    if sd.type != "symbol_declaration":
                        continue
                    name = _declared_name(sd.child_by_field_name("name"))
                    if name:
                        _field(n, name)
                return
            for c in n.children:
                parse_budget.checkpoint()
                _visit(c)

        _visit(obj)

    def _walk(node, scope: str = ""):
        if node.type in ("proc_declaration", "func_declaration",
                         "template_declaration", "macro_declaration",
                         "method_declaration", "iterator_declaration",
                         "converter_declaration"):
            # #843: the `name` field through `_declared_name` (a direct
            # `identifier` child skipped every exported routine and operator).
            name = _declared_name(node.child_by_field_name("name"))
            if name:
                qualified = f"{scope}.{name}" if scope else name
                kind_map = {
                    "proc_declaration": "proc",
                    "func_declaration": "func",
                    "template_declaration": "template",
                    "macro_declaration": "macro",
                    "method_declaration": "method",
                    "iterator_declaration": "iterator",
                    "converter_declaration": "converter",
                }
                kind_label = kind_map.get(node.type, "proc")
                params = _first_child_of_type(node, "parameter_declaration_list")
                sig = f"{kind_label} {name}"
                if params:
                    sig += _text(params)
                # Check for return type
                for i, child in enumerate(node.children):
                    parse_budget.checkpoint()
                    if child.type == ":" and i + 1 < len(node.children):
                        rt = node.children[i + 1]
                        if rt.type == "type_expression":
                            sig += f": {_text(rt)}"
                        break
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "function"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="function", language="nim",
                    signature=sig[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
            return

        elif node.type == "type_section":
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "type_declaration":
                    tsd = _first_child_of_type(child, "type_symbol_declaration")
                    # #843: the node TEXT carried a generic's `[T]` and a
                    # backticked name's backticks; the `name` field does not.
                    name = _declared_name(tsd.child_by_field_name("name")) if tsd else None
                    if name:
                        qualified = f"{scope}.{name}" if scope else name
                        sig_text = _text(child).split("\n")[0].strip()[:120]
                        container = Symbol(
                            id=make_symbol_id(filename, qualified, "type"),
                            file=filename, name=name, qualified_name=qualified,
                            kind="type", language="nim",
                            signature=sig_text,
                            docstring="",
                            line=child.start_point[0] + 1,
                            end_line=child.end_point[0] + 1,
                            byte_offset=child.start_byte,
                            byte_length=child.end_byte - child.start_byte,
                            content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                        )
                        symbols.append(container)
                        _object_fields(child, container)
            return

        elif node.type in ("var_section", "let_section", "const_section"):
            section_kind = node.type.split("_")[0]  # var/let/const
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "variable_declaration":
                    sdl = _first_child_of_type(child, "symbol_declaration_list")
                    ident = _first_child_of_type(child, "identifier")
                    name_node = sdl or ident
                    if name_node:
                        name = _text(name_node).strip().rstrip("*")
                        qualified = f"{scope}.{name}" if scope else name
                        sig = f"{section_kind} {_text(child).strip()}"[:120]
                        symbols.append(Symbol(
                            id=make_symbol_id(filename, qualified, "constant"),
                            file=filename, name=name, qualified_name=qualified,
                            kind="constant", language="nim",
                            signature=sig,
                            docstring="",
                            line=child.start_point[0] + 1,
                            end_line=child.end_point[0] + 1,
                            byte_offset=child.start_byte,
                            byte_length=child.end_byte - child.start_byte,
                            content_hash=compute_content_hash(source_bytes[child.start_byte:child.end_byte]),
                        ))
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Tcl custom parser
# ---------------------------------------------------------------------------

def _parse_tcl_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from Tcl source code using tree-sitter."""
    parser = get_parser("tcl")
    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _walk(node, scope: str = ""):
        if node.type == "procedure":
            # proc NAME ARGS BODY
            children = [c for c in node.children if c.is_named]
            # First named child after 'proc' is the name (simple_word),
            # second is arguments
            name_node = None
            args_node = None
            for child in children:
                parse_budget.checkpoint()
                if child.type == "simple_word" and name_node is None:
                    name_node = child
                elif child.type == "arguments" and name_node is not None:
                    args_node = child
                    break
            if name_node:
                name = _text(name_node)
                qualified = f"{scope}::{name}" if scope else name
                sig = f"proc {name}"
                if args_node:
                    sig += f" {_text(args_node)}"
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "function"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="function", language="tcl",
                    signature=sig[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                ))
                # Walk into body for nested procs
                for child in node.children:
                    parse_budget.checkpoint()
                    if child.type == "braced_word":
                        for inner in child.children:
                            parse_budget.checkpoint()
                            _walk(inner, qualified)
                return

        elif node.type == "namespace":
            # namespace eval NAME { ... }
            wl = None
            for child in node.children:
                parse_budget.checkpoint()
                if child.type == "word_list":
                    wl = child
                    break
            if wl:
                named = [c for c in wl.children if c.type == "simple_word"]
                if len(named) >= 2 and _text(named[0]) == "eval":
                    ns_name = _text(named[1])
                    qualified = f"{scope}::{ns_name}" if scope else ns_name
                    symbols.append(Symbol(
                        id=make_symbol_id(filename, qualified, "class"),
                        file=filename, name=ns_name, qualified_name=qualified,
                        kind="class", language="tcl",
                        signature=f"namespace eval {ns_name}",
                        docstring="",
                        line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        byte_offset=node.start_byte,
                        byte_length=node.end_byte - node.start_byte,
                        content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    ))
                    # Walk inside the braced_word for nested procs
                    for child in wl.children:
                        parse_budget.checkpoint()
                        if child.type == "braced_word":
                            for inner in child.children:
                                parse_budget.checkpoint()
                                _walk(inner, qualified)
                    return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# D language custom parser
# ---------------------------------------------------------------------------

def _parse_dlang_symbols(source_bytes: bytes, filename: str) -> list[Symbol]:
    """Extract symbols from D source code using tree-sitter."""
    parser = get_parser("d")
    tree = parser.parse(source_bytes)
    symbols: list[Symbol] = []

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _first_child_of_type(node, *types):
        for child in node.children:
            parse_budget.checkpoint()
            if child.type in types:
                return child
        return None

    def _walk(node, parent: Optional[Symbol] = None):
        if node.type == "module_def":
            # Walk children (module_declaration, then actual definitions)
            for child in node.children:
                parse_budget.checkpoint()
                _walk(child, parent)
            return

        elif node.type == "function_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                # #776: a function declared inside an aggregate is a method. D
                # spells both with `function_declaration`, so the owner is the
                # only thing that tells them apart -- the same question
                # `_member_of` just answered, not a second rule.
                kind = "method" if parent is not None else "function"
                ret_type = _first_child_of_type(node, "type")
                params = _first_child_of_type(node, "parameters")
                sig = ""
                if ret_type:
                    sig = f"{_text(ret_type)} "
                sig += name
                if params:
                    sig += _text(params)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="dlang",
                    signature=sig[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
            return

        elif node.type in ("class_declaration", "struct_declaration",
                           "interface_declaration"):
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                keyword = node.type.replace("_declaration", "")
                container = Symbol(
                    id=make_symbol_id(filename, qualified, "class"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="class", language="dlang",
                    signature=f"{keyword} {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                )
                symbols.append(container)
                # Walk into body for methods
                body = _first_child_of_type(node, "aggregate_body")
                if body:
                    for child in body.children:
                        parse_budget.checkpoint()
                        _walk(child, container)
                return

        elif node.type == "enum_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "type"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="type", language="dlang",
                    signature=f"enum {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
            return

        elif node.type == "variable_declaration":
            # #776: a D aggregate's state was never extracted.
            #
            # ⚠⚠ **Only INSIDE an aggregate, and the guard is here rather than
            # in a comment.** A module-scope `int x = 1;` is the SAME node
            # type, so an unguarded branch adds a whole new symbol class to
            # every D file in every user's index -- a scope change nobody asked
            # for, under an issue about class state. The first draft carried
            # this sentence with no `parent is None` test under it, which is a
            # comment describing a rule the code did not have. Module-scope
            # bindings are their own decision, with their own kind question
            # (`variable` vs `constant`, #807's shape) and their own issue.
            if parent is None:
                return
            kind = dlang_variable_kind(node) or "field"
            for declarator in node.children:
                parse_budget.checkpoint()
                if declarator.type != "declarator":
                    continue
                ident = _first_child_of_type(declarator, "identifier")
                if not ident:
                    continue
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, kind),
                    file=filename, name=name, qualified_name=qualified,
                    kind=kind, language="dlang",
                    signature=_text(node).split(";")[0].strip()[:120],
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
            return

        elif node.type == "template_declaration":
            ident = _first_child_of_type(node, "identifier")
            if ident:
                name = _text(ident)
                qualified, owner_id = _member_of(parent, name)
                symbols.append(Symbol(
                    id=make_symbol_id(filename, qualified, "function"),
                    file=filename, name=name, qualified_name=qualified,
                    kind="function", language="dlang",
                    signature=f"template {name}",
                    docstring="",
                    line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    byte_offset=node.start_byte,
                    byte_length=node.end_byte - node.start_byte,
                    content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
                    parent=owner_id,
                ))
            return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, parent)

    _walk(tree.root_node)
    return symbols


# ---------------------------------------------------------------------------
# Racket custom parser
# ---------------------------------------------------------------------------
#
# Racket's tree-sitter grammar is fully HOMOICONIC: there are NO named `define`
# or `struct` nodes. Every form is `list` -> [symbol("define"), ...], and `(...)`
# and `[...]` share the node type `list` (they differ only in the ANONYMOUS
# first child), so every child scan below filters on `is_named`. Dispatch is on
# the TEXT of the head symbol, exactly as in _parse_clojure_symbols.

#: Values that make `(define name VALUE)` a procedure rather than a constant.
#: `match-lambda` and `thunk` are macros that expand to a lambda, and that is
#: visible in the text; leaving them out filed `(define a (match-lambda ...))`
#: under `callable_unknowable` in the fidelity harness, which it is not.
_RACKET_LAMBDA_HEADS = frozenset({
    "lambda", "λ", "case-lambda", "opt-lambda", "kw-lambda",
    "match-lambda", "match-lambda*", "match-lambda**", "thunk", "thunk*",
})

#: Heads of a class expression, for `(define C (class object% ...))`.
_RACKET_CLASS_HEADS = frozenset({"class", "class*", "mixin"})

#: Container forms that open a scope for their body.
_RACKET_MODULE_FORMS = frozenset({"module", "module+", "module*"})

#: Only legal inside a class body, so seeing one IS the evidence -- these are
#: `method` unconditionally rather than conditional on class detection, so a
#: `(define c% (class* ...))` shape we did not recognise still kinds correctly.
_RACKET_METHOD_FORMS = frozenset({
    "define/public", "define/private", "define/override", "define/augment",
    "define/pubment", "define/overment", "define/public-final",
    "define/override-final", "define/augride",
})

#: `define`-shaped forms: children[1] is either a header list or a bare symbol.
#: `define-inline` (racket/performance-hint), rackunit's `define-check`
#: family and the unit forms all bind exactly what `define` would from the
#: same header; each was `(no symbols)` before it was listed.
_RACKET_DEFINE_FORMS = frozenset({
    "define", "define/contract", "define/match", "define-for-syntax",
    "define-inline", "define-check", "define-simple-check", "define-binary-check",
    "define-unit", "define-compound-unit", "define-compound-unit/infer",
})

#: Macro definitions. `function` follows Clojure's and Common Lisp's
#: `defmacro` -> function: a macro is invoked in operator position.
#: ⚠ `define-syntax-parse-rule` is the CURRENT name of `define-simple-macro`;
#: listing the deprecated spelling and not the live one meant every macro
#: written after the rename was invisible. `define-sequence-syntax` alone hid
#: `range`, `inclusive-range`, `in-generator` and 19 names in
#: racket/private/for.rkt from the fidelity corpus.
_RACKET_SYNTAX_FORMS = frozenset({
    "define-syntax", "define-syntax-rule", "define-simple-macro",
    "define-syntax-parser", "define-syntax-parse-rule", "define-syntax-parameter",
    "define-sequence-syntax", "define-match-expander",
})

#: Multiple-value binding forms; children[1] is a list of names.
_RACKET_VALUES_FORMS = frozenset({
    "define-values", "define-syntaxes", "define-values-for-syntax",
})

#: head -> kind, where the name is always children[1] and must be a `symbol`.
#: `struct` -> class, not type: VALID_KINDS documents `class` as covering
#: "Classes, structs, modules-as-containers", _parse_commonlisp_symbols maps
#: `defstruct` -> class, and a Racket struct has a real supertype chain.
#: `type` stays reserved for `define-type`, which is a genuine alias.
_RACKET_NAMED_FORMS = {
    "struct": "class",
    "define-struct": "class",
    "struct/contract": "class",
    "define-struct/contract": "class",
    # racket/serialize. Binds the same accessor set as `struct` plus a
    # `deserialize-info:<name>-v<n>` the expander confirms we do not model.
    "serializable-struct": "class",
    "serializable-struct/versions": "class",
    "define-type": "type",
    "define-signature": "type",
    "define-generics": "type",
    "define-predicate": "function",
    "define-runtime-path": "constant",
}

#: Header-or-symbol forms that bind a syntax CLASS (syntax/parse): a
#: compile-time pattern name, so `type` rather than `function`. 92 pkgs files
#: use them and every one was `(no symbols)`.
_RACKET_TYPE_HEADER_FORMS = frozenset({
    "define-syntax-class", "define-splicing-syntax-class",
})

#: `(define-logger app)` binds `app-logger` and one `log-app-<level>` macro
#: per level, none of which occur in the file text -- the struct-accessor
#: situation again. 25 pkgs files; treating `app` as the binding fabricates
#: a name (measured: 168 such names across the collects tree when `def*`
#: heads were guessed at).
_RACKET_LOGGER_LEVELS = ("fatal", "error", "warning", "info", "debug")

#: ⚠ LOAD-BEARING. These are NAMED WRAPPER nodes whose child is a real `list`,
#: so without this guard `#;(define x 1)` and `'(define x 1)` both extract as
#: LIVE symbols. `#;` is how Racketeers disable code, so a disabled definition
#: would appear in outlines and count as live for dead-code analysis.
_RACKET_SKIP_WRAPPERS = frozenset({
    "sexp_comment", "quote", "quasiquote", "syntax", "quasisyntax",
    "unquote", "unquote_splicing", "comment", "block_comment",
})

#: Do NOT descend: their child `list`s are shaped like define headers, or their
#: bodies are internal-definition contexts rather than module scope.
#:
#: ⚠ The conditional forms are here for a measured reason. A `define` inside a
#: `(when ...)` body is an INTERNAL definition -- `racket/interactive.rkt` has
#: `(when (collection-file-path ...) (define toplevel-prefix ...))`, and that
#: name is not requirable from the module. Emitting it told the caller a
#: binding exists that they cannot import. `begin` is deliberately ABSENT: it
#: splices, so a `define` inside it really is module-level.
_RACKET_OPAQUE_HEADS = frozenset({
    "lambda", "λ", "case-lambda", "let", "let*", "letrec", "let-values",
    "let*-values", "letrec-values", "let-syntax", "letrec-syntax", "let/cc",
    "let/ec", "parameterize", "syntax-rules", "syntax-case", "provide",
    "require", "when", "unless", "cond", "case", "if", "with-handlers",
    "match", "match*",
})

#: The ONLY forms whose body still contributes MODULE-LEVEL bindings. `begin`
#: splices, so `(begin (define a 1))` really does define `a` at module scope;
#: nothing else does.
#:
#: ⚠⚠ This set is what makes the walker's descent rule an ALLOW-LIST. A `define`
#: nested inside any other form is an INTERNAL definition and is not requirable
#: -- measured on `racket/private/dict.rkt`, where `(define dict-ref hash-ref)`
#: appears five times inside `#:fast-defaults` clauses of a `define-generics`
#: form, and on `racket/set.rkt`, where `elem/c` / `cmp/c` / `lazy?` are locals
#: inside a contract macro. Descending into unrecognised forms reported all of
#: them as module-level bindings that no caller can import.
#:
#: `begin-encourage-inline` (racket/performance-hint) is `begin` with an
#: inlining hint; its absence here hid `sqr`, `sgn`, `conjugate` and every
#: predicate in racket/private/math-predicates.rkt -- 32 human-typed names in
#: the fidelity corpus, filed as macro output that no parser could reach.
_RACKET_SPLICING_HEADS = frozenset({
    "begin", "begin-for-syntax", "#%module-begin", "#%plain-module-begin",
    "begin-encourage-inline",
})

#: Descend, but do NOT count the head as a call. Distinct from
#: _RACKET_OPAQUE_HEADS: a call inside an `if` branch is a real call, `if`
#: itself is not. Conflating the two sets loses real edges.
_RACKET_NON_CALL_HEADS = (
    _RACKET_OPAQUE_HEADS
    | _RACKET_DEFINE_FORMS
    | _RACKET_SYNTAX_FORMS
    | _RACKET_VALUES_FORMS
    | _RACKET_METHOD_FORMS
    | _RACKET_MODULE_FORMS
    | _RACKET_CLASS_HEADS
    | frozenset(_RACKET_NAMED_FORMS)
    | frozenset({
        "if", "cond", "case", "when", "unless", "and", "or", "begin", "begin0",
        "set!", "match", "match*", "match-define", "with-handlers", "else",
        "define", "quote", "quasiquote", "unquote", "syntax", "quasisyntax",
        "for", "for*", "for/list", "for*/list", "for/fold", "for*/fold",
        "for/vector", "for/hash", "for/sum", "for/and", "for/or", "for/first",
        "for/last", "for/set", "do", "delay", "lazy", "time", ":", "->", "->*",
        "struct-out", "all-defined-out", "all-from-out", "rename-out",
        "prefix-out", "except-out", "contract-out", "only-in", "rename-in",
        "prefix-in", "except-in", "for-syntax", "for-template", "for-label",
        "submod", "#%app", "#%module-begin",
    })
)

#: Binding-clause holders: `(let ([x (helper 1)]) ...)`. The head of
#: `[x (helper 1)]` is a binding, not a call, so the clause list is skipped for
#: head collection while its VALUE expressions are still walked. `for` and
#: `for*` are here; every `for/...` and `for*/...` variant is matched by
#: prefix in `_collect_calls`, so `for/sum` cannot be forgotten the way it
#: was. `match-let` and friends fit the same shape: a clause's first element
#: is a PATTERN, its rest is walked.
_RACKET_BINDING_CLAUSE_FORMS = frozenset({
    "let", "let*", "letrec", "let-values", "let*-values", "letrec-values",
    "let-syntax", "letrec-syntax", "parameterize", "for", "for*", "do",
    "with-syntax", "with-syntax*", "match-let", "match-let*", "match-letrec",
    "match-let-values", "match-let*-values",
})

#: `for/fold`-shaped: an accumulator clause list AND an iteration clause list.
_RACKET_TWO_CLAUSE_FORMS = frozenset({
    "for/fold", "for*/fold", "for/foldr", "for*/foldr", "for/lists", "for*/lists",
})

#: Forms whose children[1] is a HEADER or a parameter list, never a call:
#: `(define (f x) ...)`, `(lambda (x y) ...)`, `(define-values (a b) ...)`.
#: ⚠ Measured before this existed: every lambda's first parameter was a
#: "call" of the enclosing function, so a parameter named like a function
#: under test made `get_untested_symbols` count it tested.
_RACKET_HEADER_FORMS = (
    _RACKET_DEFINE_FORMS | _RACKET_SYNTAX_FORMS | _RACKET_VALUES_FORMS
    | _RACKET_METHOD_FORMS
    | frozenset({"lambda", "λ", "opt-lambda", "kw-lambda", "match-define",
                 "match-define-values", "define-syntax-parameter",
                 "define-match-expander", "define-inline", "define-check",
                 "define-simple-check", "define-binary-check", "define-unit",
                 "define-sequence-syntax", "define-syntax-class",
                 "define-splicing-syntax-class"})
)

#: Clause forms whose clauses START with a pattern or a parameter list:
#: `(match v [(list a b) ...])`, `(case-lambda [(x) x] [(x y) y])`. The
#: pattern's head (`list`, `cons`, `?`) is not a call; the clause body is.
#: Value is the index of the first clause in the named children.
_RACKET_PATTERN_CLAUSE_FORMS = {
    "match": 2, "match*": 2, "match-lambda": 1, "match-lambda*": 1,
    "match-lambda**": 1, "case-lambda": 1, "syntax-case": 3, "syntax-case*": 4,
    "syntax-parse": 2, "syntax-parser": 1, "syntax-rules": 2,
}

#: Not descended for calls at all. `provide`/`require` name bindings, not
#: calls (`(contract-out [f ...])` made `f` a call of itself); the struct
#: family holds a field list and option lambdas whose parameters landed on
#: whichever synthesised accessor was emitted last; class-body declarations
#: hold `[name default]` clauses.
_RACKET_CALL_OPAQUE = (
    frozenset(_RACKET_NAMED_FORMS)
    | frozenset({"provide", "require", "quote-syntax", "init", "init-field",
                 "field", "inherit", "inherit-field", "inherit/super",
                 "inherit/inner", "rename-super", "rename-inner", "public",
                 "private", "override", "augment", "abstract", "inspect",
                 "define-signature", "define-generics", "define-logger",
                 "struct-out", "all-defined-out", "all-from-out"})
)

#: `(send obj method arg ...)`: the reference that matters is METHOD.
_RACKET_SEND_FORMS = frozenset({
    "send", "send/apply", "send/keyword-apply", "dynamic-send", "send*", "send+",
})

#: `(new cls% [init val] ...)`: constructing is a use of CLS%; the init
#: clauses are bindings.
_RACKET_INSTANCE_FORMS = frozenset({"new", "instantiate", "make-object"})

#: None of the clause / header / send / instance forms is itself a call.
_RACKET_NON_CALL_HEADS = (
    _RACKET_NON_CALL_HEADS
    | _RACKET_BINDING_CLAUSE_FORMS | _RACKET_TWO_CLAUSE_FORMS
    | _RACKET_HEADER_FORMS | frozenset(_RACKET_PATTERN_CLAUSE_FORMS)
    | _RACKET_SEND_FORMS | _RACKET_INSTANCE_FORMS
    | frozenset({"for/foldr", "for*/foldr", "for/lists", "for*/lists",
                 "for/product", "for*/product", "for/hasheq", "for/hasheqv",
                 "for*/hash", "for*/vector", "for*/sum", "for*/and", "for*/or",
                 "for*/first", "for*/last", "for*/set", "for/stream",
                 "for*/stream", "for/async", "let/cc", "let/ec",
                 "thunk", "thunk*"})
)


def _racket_named(node) -> list:
    """Named children only -- skips the anonymous ``(`` / ``[`` / ``)`` / ``]``."""
    return [c for c in node.children if c.is_named]


def _racket_head_name(node):
    """Descend the left spine of a (possibly curried) define header.

    ``(f x)`` -> ``f``; ``((f a) b)`` -> ``f``; ``(((f a) b) c)`` -> ``f``.
    Returns None for ``(define () 1)`` / ``(define ("s") 1)``, so the caller's
    ``if name_node is None: return`` is the only guard needed. The depth cap
    means a pathological or ERROR-recovered tree cannot spin.
    """
    cur, depth = node, 0
    while cur is not None and cur.type == "list" and depth < 8:
        parse_budget.checkpoint()
        named = _racket_named(cur)
        if not named:
            return None
        first = named[0]
        if first.type == "symbol":
            return first
        cur, depth = first, depth + 1
    return None



#: Struct forms that bind a `make-<name>` constructor. Plain `struct` does NOT
#: -- it binds `<name>` itself -- and getting this backwards invents a name.
_RACKET_MAKE_CONSTRUCTOR_FORMS = frozenset({"define-struct", "define-struct/contract"})


def _racket_struct_derived(form: str, name: str, kids: list, text) -> list[tuple[str, str, str, str]]:
    """Names a Racket struct form binds that appear NOWHERE in the source text.

    `(struct posn (x y))` binds `posn?`, `posn-x`, `posn-y` and `struct:posn` in
    addition to `posn`, and those are the names callers actually write. None of
    them occur in the file, so they can only be reached by synthesis.

    Returns (name, signature, role, kind) tuples. Grounded on Racket's own expander
    rather than on the documentation -- every rule below was checked against
    `expand` output for that variant:

      * ``<name>?`` and one ``<name>-<field>`` per field: bound by EVERY variant
        (`struct`, `define-struct`, `struct/contract`, `define-struct/contract`,
        `serializable-struct`), and unaffected by `#:omit-define-syntaxes`,
        `#:constructor-name` or `#:name`.
      * ⚠ **Own fields only.** `(struct derived base (c))` binds `derived-c` and
        NOT `derived-a` -- inherited fields keep the supertype's accessors. The
        supertype occupies the slot before the field list, so the field list is
        the FIRST list child after the name, never a fixed index.
      * ``set-<name>-<field>!`` only under struct-level ``#:mutable`` or a
        per-field ``[f #:mutable]``.
      * ``make-<name>`` only for the `define-struct` family; plain `struct`
        binds `<name>` as the constructor instead.
      * ``#:constructor-name`` / ``#:extra-constructor-name`` bind the name that
        FOLLOWS the keyword, and `<name>` stays bound either way.
      * ``#:name`` / ``#:extra-name`` likewise bind their argument, as a struct
        TYPE name rather than a callable -- verified against `expand`, which
        keeps `struct:<name>` bound alongside it in both cases.

    ``struct:<name>`` is deliberately NOT emitted. It is a struct-type
    descriptor almost nobody calls directly, and one more symbol matching every
    query for the struct is pure ranking noise.
    """
    rest = kids[2:]
    field_list = next((c for c in rest if c.type == "list"), None)
    if field_list is None:
        return []

    struct_mutable = any(c.type == "keyword" and text(c) == "#:mutable" for c in kids)
    out: list[tuple[str, str, str, str]] = [
        (f"{name}?", f"({name}? v)", "predicate", "function")
    ]

    field_names: list[str] = []
    for f in _racket_named(field_list):
        parse_budget.checkpoint()
        if f.type == "symbol":
            fname, fmut = text(f), struct_mutable
        elif f.type == "list":
            fk = _racket_named(f)
            if not fk or fk[0].type != "symbol":
                continue
            fname = text(fk[0])
            fmut = struct_mutable or any(
                c.type == "keyword" and text(c) == "#:mutable" for c in fk
            )
        else:
            continue
        field_names.append(fname)
        out.append((f"{name}-{fname}", f"({name}-{fname} v)",
                    f"accessor for field {fname}", "function"))
        if fmut:
            out.append((
                f"set-{name}-{fname}!",
                f"(set-{name}-{fname}! v x)",
                f"setter for field {fname}",
                "function",
            ))

    args = " ".join(field_names)
    # ⚠ `#:constructor-name` REPLACES the default constructor; only
    # `#:extra-constructor-name` ADDS one alongside it. Emitting `make-<name>`
    # regardless invented `make-base-object/c` for
    # `(define-struct base-object/c (...) #:constructor-name NEVER_CALL_THIS)`
    # in racket/private/object-c.rkt -- a name the expander says is not bound.
    replaced = any(
        c.type == "keyword" and text(c) == "#:constructor-name" for c in kids
    )
    if form in _RACKET_MAKE_CONSTRUCTOR_FORMS and not replaced:
        out.append((f"make-{name}", f"(make-{name} {args})".replace(" )", ")"),
                    "constructor", "function"))
    #: keyword -> (role, kind, is_callable). `#:name`/`#:extra-name` bind a
    #: struct TYPE transformer, not something you call, so they are not emitted
    #: as functions.
    _named_by_keyword = {
        "#:constructor-name": ("constructor", "function", True),
        "#:extra-constructor-name": ("constructor", "function", True),
        "#:name": ("type name", "type", False),
        "#:extra-name": ("type name", "type", False),
        # Typed Racket: `(struct posn ([x : Real]) #:type-name Posn)` binds
        # `Posn` as the TYPE and keeps `posn` as the constructor.
        "#:type-name": ("type name", "type", False),
    }
    for i, c in enumerate(kids):
        parse_budget.checkpoint()
        if c.type != "keyword":
            continue
        spec = _named_by_keyword.get(text(c))
        if spec and i + 1 < len(kids) and kids[i + 1].type == "symbol":
            role, kind, callable_ = spec
            cname = text(kids[i + 1])
            sig = f"({cname} {args})".replace(" )", ")") if callable_ else cname
            out.append((cname, sig, role, kind))
    return out



#: Kinds a declared form may claim. Deliberately narrower than VALID_KINDS:
#: `method` belongs to a class body, and `template` / `import` describe things
#: no Racket defining form produces.
_RACKET_DECLARED_KINDS = frozenset({"function", "constant", "class", "type"})


def _racket_declared_forms(repo: Optional[str]) -> dict[str, str]:
    """User-declared defining forms for this project, as {head: kind}.

    A Racket project routinely defines its own defining forms with
    `define-syntax`, and what those bind cannot be recovered from the text --
    `(defstep (check-admin) ...)` looks exactly like a function call. Two
    automatic guesses were measured against Racket's expander and both invent
    names: treating any `def*` head as a definition recovers 140 real names and
    fabricates 225, and restricting that to macros the repo defines itself
    still fabricates 168. So the only sound source is the user saying so.

    ⚠ The declaration carries the KIND only. Where the name sits is read off
    the source instead of declared, because it is visible there and because a
    single form is not consistent: measured on one project, `defstep` appears
    44 times as `(defstep (name args) ...)` and once as `(defstep name ...)`.
    A declared position would have missed the odd one out.

    ⚠ This is an ASSERTION, not an inference. A wrong declaration puts a name
    in the index that Racket does not bind, and `benchmarks/racket_fidelity/`
    cannot catch it -- the harness only knows forms it can see expanded.
    Malformed entries are skipped individually, so a typo costs the one form
    rather than the whole file.
    """
    if not repo:
        return {}
    try:
        from ..config import get as _cfg_get
        declared = _cfg_get("racket_definition_forms", {}, repo=repo) or {}
    except Exception:
        logger.debug("racket_definition_forms unavailable", exc_info=True)
        return {}
    if not isinstance(declared, dict):
        return {}
    out: dict[str, str] = {}
    for head, kind in declared.items():
        # `isinstance` first: a dict or list value is unhashable and a bare
        # `in frozenset` on it raises rather than skipping the entry.
        parse_budget.checkpoint()
        if isinstance(head, str) and isinstance(kind, str) and kind in _RACKET_DECLARED_KINDS:
            out[head] = kind
        else:
            logger.debug("skipping racket_definition_forms entry %r: %r", head, kind)
    return out


# ---------------------------------------------------------------------------
# The `#lang` gate
# ---------------------------------------------------------------------------
#
# ⚠⚠ tree-sitter-racket parses S-EXPRESSIONS. A `#lang` line names a READER,
# and a reader can make the file's surface syntax anything at all: `#lang
# punct` is Markdown, `#lang scribble/manual` is prose, `#lang conscript` is
# at-exp text over Racket. All of them carry a `.rkt` extension, and none of
# them were looked at before this gate existed -- the walker parsed every
# `.rkt` as if it were `racket/base`.
#
# Measured on 207 `#lang conscript` files: tree-sitter reported `has_error` on
# 159, found 39% of the reader-level definitions, and FABRICATED ~100 -- an
# internal `define` promoted to module level when error recovery flattened
# the tree. The cause is four characters that are prose inside an at-exp text
# body and tokens to the grammar: `;` opens a comment, `"` opens a string that
# never closes (and takes every later definition in the file with it), `#`
# and `|` are reader prefixes. On 94 `#lang punct` files the walker emitted
# one symbol, which was correct -- Markdown has no `(define` heads -- but a
# Markdown document ABOUT Racket carries `(define ...)` in its code samples,
# and those are not bindings.
#
# So the tier is decided from the `#lang` line BEFORE the grammar runs:
#
#   sexp    the surface syntax is S-expressions -- walk as-is.
#   at-exp  blank every `{...}` text body to spaces (offsets preserved) and
#           walk the paren skeleton, where every definition lives.
#   text    a document language. Emit nothing; the file stays text-searchable.
#
# ⚠ An UNLISTED lang is `text`, by the asymmetry this whole parser is built
# on: a missed definition makes an agent read the file, a fabricated one makes
# it act on a name that does not exist. `racket_langs` in config promotes a
# project's own lang -- `{"conscript": "at-exp"}` -- because the project is the
# only party that knows what its reader produces.

#: `#lang` may follow "comment forms": `;` lines, `#| |#` blocks (one level --
#: a regex cannot nest, and a nested block above a `#lang` line has not been
#: seen), and a `#!` shebang. openssl/mzssl.rkt opens with a 900-byte block
#: comment; without the block alternative it read as a `#lang`-less module.
_RACKET_LANG_RE = re.compile(
    rb"\A(?:[ \t\r\n]|;[^\n]*\n|#\|(?:[^|]|\|(?!#))*\|#|#![^\n]*\n)*"
    rb"#lang[ \t]+([^\s]+)(?:[ \t]+([^\s]+))?"
)

#: Exact names, plus every `name/...` sub-path, whose reader is the default
#: S-expression reader (or a wrapper over it that keeps the syntax).
_RACKET_SEXP_LANGS = frozenset({
    "racket", "typed/racket", "typed-racket", "s-exp", "info", "setup/infotab",
    "scheme", "mzscheme", "plai", "plait", "htdp", "lang", "eopl", "frtime",
    "web-server", "br", "lazy", "slideshow", "deinprogramm", "algol60",
    "racket/gui", "racket/unit", "racket/signature", "racket/load",
    "rosette",   # `#lang s-exp syntax/module-reader rosette`: the default reader
})

#: Document languages whose text is prose. A `(define ...)` in them is a code
#: sample, not a binding.
_RACKET_TEXT_LANGS = frozenset({
    "scribble", "pollen", "punct", "markdown", "brag", "datalog", "frog",
    "rhombus", "sweet-exp", "honu", "reader",
})

#: Langs that take ANOTHER lang as their argument. The at-exp wrappers change
#: the reader (text bodies) and each has its command character: `pollen/mode`
#: is `make-at-readtable #:command-char #\◊` over its argument, hardcoded in
#: pollen/mode.rkt (measured on 7 `#lang pollen/mode racket/base` files,
#: 5,977 nodes and 51 at-forms: none differ from Racket's reader). The rest are transparent wrappers
#: whose syntax is whatever the argument's is.
_RACKET_ATEXP_WRAPPER_CHARS = {"at-exp": "@", "pollen/mode": "◊"}
_RACKET_ATEXP_WRAPPERS = frozenset(_RACKET_ATEXP_WRAPPER_CHARS)
_RACKET_TRANSPARENT_WRAPPERS = frozenset({"debug", "errortrace", "profile"})

_RACKET_TIERS = frozenset({"sexp", "at-exp", "text"})


def _racket_lang_of(source_bytes: bytes) -> tuple[Optional[str], Optional[str]]:
    """The `#lang` line as (lang, argument-lang). (None, None) when absent.

    Only the head of the file is read: a `#lang` line must be the first
    non-comment form, and a `(module ...)` file has none -- which means the
    DEFAULT reader, i.e. S-expressions.
    """
    m = _RACKET_LANG_RE.match(source_bytes[:4096])
    if not m:
        return None, None
    lang = m.group(1).decode("utf-8", errors="replace")
    arg = m.group(2).decode("utf-8", errors="replace") if m.group(2) else None
    return lang, arg


def _racket_lang_matches(lang: str, names) -> bool:
    return lang in names or any(lang.startswith(n + "/") for n in names)


#: The at-exp command character unless a lang declares another. Racket's
#: `make-at-readtable` takes `#:command-char`; Pollen uses `◊`.
_RACKET_DEFAULT_COMMAND_CHAR = "@"


def _racket_lang_config(repo: Optional[str]) -> dict[str, tuple[str, str]]:
    """`racket_langs` from config, validated entry by entry, as
    {lang: (tier, command_char)}.

    A value is either a tier (`"at-exp"`) or an object
    (`{"tier": "at-exp", "command_char": "◊"}`). The command character must
    be ONE non-whitespace character; a malformed entry costs that entry,
    never the file (same rule as `racket_definition_forms`).
    """
    if not repo:
        return {}
    try:
        from ..config import get as _cfg_get
        declared = _cfg_get("racket_langs", {}, repo=repo) or {}
    except Exception:
        logger.debug("racket_langs unavailable", exc_info=True)
        return {}
    if not isinstance(declared, dict):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for lang, value in declared.items():
        parse_budget.checkpoint()
        tier, cc = value, _RACKET_DEFAULT_COMMAND_CHAR
        if isinstance(value, dict):
            tier = value.get("tier")
            cc = value.get("command_char", _RACKET_DEFAULT_COMMAND_CHAR)
        if (isinstance(lang, str) and isinstance(tier, str) and tier in _RACKET_TIERS
                and isinstance(cc, str) and len(cc) == 1 and not cc.isspace()):
            out[lang] = (tier, cc)
        else:
            logger.debug("skipping racket_langs entry %r: %r", lang, value)
    return out


def _racket_configured_langs(repo: Optional[str]) -> dict[str, str]:
    """`racket_langs` as {lang: tier} -- the view the tier decision reads."""
    return {lang: tier for lang, (tier, _cc) in _racket_lang_config(repo).items()}


def _racket_command_char(written: str, repo: Optional[str]) -> bytes:
    """The command character for a file whose `#lang` line reads `written`.

    `#lang at-exp X` is Racket's own at-exp reader and always `@`. A
    configured lang may declare its own; a transparent wrapper defers to its
    argument. UTF-8 bytes, because the reader scans bytes.
    """
    parts = written.split()
    if not parts:
        return _RACKET_DEFAULT_COMMAND_CHAR.encode()
    if parts[0] in _RACKET_ATEXP_WRAPPERS:
        return _RACKET_ATEXP_WRAPPER_CHARS[parts[0]].encode("utf-8")
    lang = parts[1] if parts[0] in _RACKET_TRANSPARENT_WRAPPERS and len(parts) > 1 else parts[0]
    for key, (_tier, cc) in _racket_lang_config(repo).items():
        parse_budget.checkpoint()
        if _racket_lang_matches(lang, {key}):
            return cc.encode("utf-8")
    return _RACKET_DEFAULT_COMMAND_CHAR.encode()


def _racket_tier(source_bytes: bytes, repo: Optional[str] = None) -> tuple[str, str]:
    """Decide how the walker may read this file: (tier, lang-as-written).

    Project config wins over the built-in lists so a project can promote its
    own lang; a wrapper resolves to the tier of its argument, except `at-exp`,
    which changes the reader itself.
    """
    lang, arg = _racket_lang_of(source_bytes)
    if lang is None:
        return "sexp", ""
    configured = _racket_configured_langs(repo)

    def _lookup(name: str) -> Optional[str]:
        for key, tier in configured.items():
            parse_budget.checkpoint()
            if _racket_lang_matches(name, {key}):
                return tier
        if _racket_lang_matches(name, _RACKET_SEXP_LANGS):
            return "sexp"
        if _racket_lang_matches(name, _RACKET_TEXT_LANGS):
            return "text"
        return None

    written = lang if arg is None else f"{lang} {arg}"
    if lang in _RACKET_ATEXP_WRAPPERS:
        # `#lang at-exp <X>`: the argument is a code lang (or is unknown, and
        # at-exp over an unknown lang is still text bodies over parens).
        inner = _lookup(arg) if arg else None
        return ("text" if inner == "text" else "at-exp"), written
    if lang in _RACKET_TRANSPARENT_WRAPPERS and arg:
        return (_lookup(arg) or "text"), written
    return (_lookup(lang) or "text"), written


def _parse_racket_symbols(
    source_bytes: bytes, filename: str, repo: Optional[str] = None
) -> list[Symbol]:
    """Extract symbols from Racket source, read by ``racket_reader.py``.

    ⚠ Not tree-sitter. A `#lang` line selects a READER, and a grammar cannot
    follow it: at-exp text bodies were prose to Racket and tokens to the
    grammar, and the grammar's error recovery re-parented internal definitions
    to module level. The reader is measured against `read-syntax` node for
    node (`benchmarks/racket_fidelity/run_reader_fidelity.py`) and produces a
    tree of the same shape, so the walk below is unchanged.

    ⚠ #414: every text read goes through ``node.text``, never
    ``source_bytes.decode()`` followed by a slice with ``start_byte`` /
    ``end_byte``. There is no offset arithmetic in this walker at all, which
    makes that bug class structurally impossible rather than merely avoided.
    Byte offsets survive only where they are correct by construction -- slicing
    ``source_bytes``, which is ``bytes``.

    ⚠ The `#lang` gate runs FIRST (see `_racket_tier`): a document language
    yields no symbols, and an at-exp file is read with `@` as the command
    character, as `#lang at-exp` does. `@` is never inferred from the text.
    """
    tier, lang = _racket_tier(source_bytes, repo)
    if tier == "text":
        logger.info(
            "racket: %s is `#lang %s`, a reader the walker does not model; "
            "no symbols emitted (the file stays text-searchable). "
            "Promote it with `racket_langs` if its syntax is S-expressions or at-exp.",
            filename, lang,
        )
        return []

    tree = read_racket(source_bytes, at_exp=(tier == "at-exp"),
                       command_char=_racket_command_char(lang, repo))
    if tree.errors:
        # Practice 2: a partial read is a real event, and the reader can say
        # WHERE. Each broken form's span is an ERROR node the walker skips
        # below; the reader resumes at the next column-0 form, so what is not
        # indexed is that form, not the rest of the file.
        first = tree.errors[0]
        n = len(tree.errors)
        logger.warning(
            "racket: %s: %s at line %d (%d read error%s); the affected form%s not indexed",
            filename, first.message, tree.point(first.pos)[0] + 1,
            n, "" if n == 1 else "s", " is" if n == 1 else "s are",
        )
    symbols: list[Symbol] = []
    calls: list[tuple[int, str]] = []
    declared = _racket_declared_forms(repo)
    seen_modules: set[str] = set()
    # `(: name type)` annotations not yet attached, by name. Typed Racket
    # code routinely declares several before defining any -- `(: a Integer)
    # (: b Integer) (define a 1) (define b 2)` -- and a single "last seen"
    # slot kept `b`'s and then cleared it against `a`. Keyed by name, an
    # annotation can only ever attach to the define of the same name.
    pending: dict[str, str] = {}

    def _text(node) -> str:
        return node.text.decode("utf-8", errors="replace")

    def _squash(s: str) -> str:
        # Racket keyword-argument headers legitimately wrap across lines, and a
        # signature holding raw newlines breaks single-line outline rendering.
        return " ".join(s.split())

    def _preceding_comment(node) -> str:
        """Contiguous ``;;`` / ``#| |#`` block immediately above a form.

        Racket has no docstring construct, but a preceding comment block is the
        community convention. The shared ``_extract_preceding_comments`` is
        reachable only from the spec-driven ``_walk_tree`` path and its
        ``_clean_comment_markers`` has no ``;`` branch, so this is local -- the
        same choice three other custom walkers in this file already made.
        """
        parts: list[str] = []
        prev = node.prev_named_sibling
        # ⚠ Adjacency is the whole rule. Without it, two wrong docstrings are
        # served as documentation: a TRAILING comment on the previous form's
        # line (`(define alpha 1) ;; about alpha` became beta's docstring),
        # and a file-header block separated from the first define by a blank
        # line (guards.rkt's "Every form here is something that LOOKS like a
        # definition..." was live-anchor's). So the chain must end on the line
        # directly above the form, each link must end on the line directly
        # above the next, and a link that starts on the line its preceding
        # non-comment sibling ends on is that sibling's trailing comment.
        expected_end = node.start_point[0] - 1
        while prev is not None and prev.type in ("comment", "block_comment"):
            parse_budget.checkpoint()
            if prev.end_point[0] != expected_end:
                break
            before = prev.prev_named_sibling
            if (before is not None
                    and before.type not in ("comment", "block_comment")
                    and before.end_point[0] == prev.start_point[0]):
                break
            text = _text(prev)
            if text.startswith("#|"):
                text = text[2:-2] if text.endswith("|#") else text[2:]
            else:
                text = text.lstrip(";")
            parts.insert(0, text.strip())
            expected_end = prev.start_point[0] - 1
            prev = before
        return "\n".join(p for p in parts if p).strip()

    def _emit(node, name, kind, sig, scope, parent_id=None, docstring=None) -> None:
        qualified = f"{scope}::{name}" if scope else name
        annotation = pending.pop(name, "")
        if annotation:
            sig = f"{sig} : {annotation}"
        symbols.append(Symbol(
            id=make_symbol_id(filename, qualified, kind),
            file=filename, name=name, qualified_name=qualified,
            kind=kind, language="racket",
            signature=_squash(sig)[:120],
            docstring=_preceding_comment(node) if docstring is None else docstring,
            parent=parent_id,
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            byte_offset=node.start_byte,
            byte_length=node.end_byte - node.start_byte,
            content_hash=compute_content_hash(source_bytes[node.start_byte:node.end_byte]),
        ))

    def _is_class_expr(node) -> bool:
        if node.type != "list":
            return False
        named = _racket_named(node)
        return bool(named) and named[0].type == "symbol" and _text(named[0]) in _RACKET_CLASS_HEADS

    def _define_value(form: str, kids):
        """The VALUE expression of a symbol-named define, and any inline type.

        ⚠ The value is not always ``kids[2]``. `(define/contract name CONTRACT
        value)` puts the contract there, and Typed Racket's `(define name :
        TYPE value)` puts a `:`. Reading ``kids[2]`` for both filed every
        contracted or annotated lambda as a `constant`, which is a false
        statement about a callable and was KNOWABLE from the text.
        Returns (value_node_or_None, annotation_text_or_None).
        """
        if form == "define/contract":
            if len(kids) >= 4:
                return kids[3], _squash(_text(kids[2]))
            return None, None
        if len(kids) >= 4 and kids[2].type == "symbol" and _text(kids[2]) == ":":
            return (kids[4] if len(kids) >= 5 else None), _squash(_text(kids[3]))
        return (kids[2] if len(kids) >= 3 else None), None

    def _value_kind(value, in_class: bool) -> str:
        """`(define name VALUE)` -- procedure or constant?"""
        if value is not None and value.type == "list":
            inner = _racket_named(value)
            if inner and inner[0].type == "symbol" and _text(inner[0]) in _RACKET_LAMBDA_HEADS:
                return "method" if in_class else "function"
        return "constant"

    def _lambda_shape(value) -> str:
        """`(lambda (x y) ...)` -> `(lambda (x y))`, for the signature."""
        inner = _racket_named(value)
        head = _text(inner[0])
        if head == "case-lambda":
            # First clause's parameter list, not the clause with its body.
            first = _racket_named(inner[1]) if len(inner) >= 2 and inner[1].type == "list" else []
            plist = _text(first[0]) if first else ""
        elif head.startswith("match-lambda") or head.startswith("thunk"):
            plist = ""
        else:
            plist = _text(inner[1]) if len(inner) >= 2 else ""
        return f"({head} {plist})".replace(" )", ")")

    def _clause_values(clause_list) -> None:
        """`([x (helper 1)] ...)`: walk each clause's VALUES, never its head."""
        for clause in _racket_named(clause_list):
            parse_budget.checkpoint()
            if clause.type == "list":
                for value in _racket_named(clause)[1:]:
                    parse_budget.checkpoint()
                    _collect_calls(value)
            # A bare symbol in clause position (`#:result acc`) is a reference
            # to a binding, not a call: nothing to collect.

    def _is_for_head(head: str) -> bool:
        return head in ("for", "for*") or head.startswith("for/") or head.startswith("for*/")

    def _collect_calls(node) -> None:
        """Head symbols in operator position, for _attribute_calls_to_symbols.

        ⚠ Every branch below exists because a BINDING position was being read
        as a call: parameter lists, `let`/`for` clause heads, `match`
        patterns, struct field lists, `provide` specs. Those references were
        attributed to the enclosing function -- or, for a struct's option
        lambdas, to whichever synthesised accessor was emitted last -- and
        fed `get_call_hierarchy`, blast radius and `get_untested_symbols`.
        """
        parse_budget.checkpoint()
        if node.type in _RACKET_SKIP_WRAPPERS or node.type == "ERROR":
            return
        if node.type != "list":
            for child in node.children:
                parse_budget.checkpoint()
                _collect_calls(child)
            return
        named = _racket_named(node)
        if not named or named[0].type != "symbol":
            # `((f a) b)` or `(#:kw ...)`: no head to record, walk everything.
            for child in node.children:
                parse_budget.checkpoint()
                _collect_calls(child)
            return
        head = _text(named[0])
        if head in _RACKET_CALL_OPAQUE:
            return
        if head in _RACKET_SEND_FORMS:
            if len(named) >= 3 and named[2].type == "symbol":
                calls.append((node.start_byte, _text(named[2])))
            for c in named[1:2] + named[3:]:
                parse_budget.checkpoint()
                _collect_calls(c)
            return
        if head in _RACKET_INSTANCE_FORMS:
            if len(named) >= 2 and named[1].type == "symbol":
                calls.append((node.start_byte, _text(named[1])))
            for clause in named[2:]:
                parse_budget.checkpoint()
                if clause.type == "list":
                    for value in _racket_named(clause)[1:]:
                        parse_budget.checkpoint()
                        _collect_calls(value)
            return
        if head not in _RACKET_NON_CALL_HEADS and not _is_for_head(head):
            calls.append((node.start_byte, head))
        rest = named[1:]
        if head in _RACKET_HEADER_FORMS or head in declared:
            # `(define (f [x (default)]) body)`: the header is skipped whole. A
            # default-value expression inside it is a lost call, which is a
            # miss; reading `f` as a call of itself was a fabrication.
            rest = named[2:]
        elif head in _RACKET_BINDING_CLAUSE_FORMS or _is_for_head(head):
            i = 1
            if head in ("let", "let*", "letrec") and rest and rest[0].type == "symbol":
                i = 2   # named let: `(let loop ([i 0]) ...)`
            n_clause_lists = 2 if head in _RACKET_TWO_CLAUSE_FORMS else 1
            for _ in range(n_clause_lists):
                parse_budget.checkpoint()
                if i < len(named) and named[i].type == "list":
                    _clause_values(named[i])
                    i += 1
            rest = named[i:]
        elif head in _RACKET_PATTERN_CLAUSE_FORMS:
            first = _RACKET_PATTERN_CLAUSE_FORMS[head]
            if head == "match*" and len(named) > 1 and named[1].type == "list":
                # `(match* (a (f b)) ...)`: a LIST of scrutinees, not a call.
                for sub in _racket_named(named[1]):
                    parse_budget.checkpoint()
                    _collect_calls(sub)
            elif head in ("syntax-case", "syntax-case*", "syntax-parse") and len(named) > 1:
                _collect_calls(named[1])   # the scrutinee; literals hold no calls
            elif head in ("match",) and len(named) > 1:
                _collect_calls(named[1])
            for clause in named[first:]:
                parse_budget.checkpoint()
                if clause.type == "list":
                    for value in _racket_named(clause)[1:]:
                        parse_budget.checkpoint()
                        _collect_calls(value)
            return
        for c in rest:
            parse_budget.checkpoint()
            _collect_calls(c)

    def _walk(node, scope: str = "", in_class: bool = False) -> None:
        # ⚠ ERROR is skipped on purpose. The reader does not recover; it
        # marks the broken form's span ERROR and resumes at the next column-0
        # form, and an extra `)` folds the indented forms it leaked back into
        # that span. An ERROR node is a form whose structure is unknown, and
        # walking one is where the fabrication class came from (measured
        # under tree-sitter: a `unit` body's internal define re-parented to
        # module level). A miss is recoverable by reading the file, a
        # fabrication is not, and the WARNING above names the file and line.
        if node.type in _RACKET_SKIP_WRAPPERS or node.type == "ERROR":
            return

        if node.type == "list":
            kids = _racket_named(node)
            if len(kids) >= 2 and kids[0].type == "symbol":
                # ⚠ NO .lower() here. _parse_commonlisp_symbols lowercases
                # because Common Lisp readers upcase; Racket is CASE-SENSITIVE,
                # and copying that line would make `(Define x 1)` a definition.
                form = _text(kids[0])

                # (: f type) -- record, emit nothing. Emitting a `type` named
                # `f` would put two same-named symbols of different kinds in one
                # file, which is strictly worse than ignoring the annotation.
                if form == ":" and kids[1].type == "symbol" and len(kids) >= 3:
                    # `(: f (-> A B))`, or the infix spelling `(: f : A -> B)`,
                    # whose type is everything after the second colon.
                    if kids[2].type == "symbol" and _text(kids[2]) == ":":
                        pending[_text(kids[1])] = _squash(" ".join(_text(k) for k in kids[3:]))
                    else:
                        pending[_text(kids[1])] = _squash(_text(kids[2]))
                    return

                if form in _RACKET_OPAQUE_HEADS:
                    return

                if form in _RACKET_MODULE_FORMS and kids[1].type == "symbol":
                    name = _text(kids[1])
                    inner = f"{scope}::{name}" if scope else name
                    # `(module+ test ...)` may appear many times in one file --
                    # Racket splices them into ONE submodule, and the docs
                    # recommend keeping tests beside the code they test. Each
                    # block emitted a `class` with the same id, and `symbols.id`
                    # is a PRIMARY KEY. The first block carries the symbol; the
                    # others contribute members under the same parent.
                    if inner not in seen_modules:
                        seen_modules.add(inner)
                        _emit(node, name, "class", f"({form} {name})", scope)
                    for c in kids[2:]:
                        # Submodule members are module-level definitions, not
                        # object members: they stay function/constant.
                        parse_budget.checkpoint()
                        _walk(c, inner, False)
                    return

                if (form == "define" and kids[1].type == "symbol"
                        and len(kids) >= 3 and _is_class_expr(kids[2])):
                    name = _text(kids[1])
                    cls_named = _racket_named(kids[2])
                    superclass = _text(cls_named[1]) if len(cls_named) >= 2 else ""
                    _emit(node, name, "class",
                          f"(define {name} (class {superclass}))".replace(" )", ")"), scope)
                    inner = f"{scope}::{name}" if scope else name
                    for c in kids[2].children:
                        parse_budget.checkpoint()
                        _walk(c, inner, True)
                    return

                if form in _RACKET_METHOD_FORMS:
                    nn = _racket_head_name(kids[1]) if kids[1].type == "list" else (
                        kids[1] if kids[1].type == "symbol" else None)
                    if nn is not None:
                        header = _text(kids[1]) if kids[1].type == "list" else _text(nn)
                        parent_id = (make_symbol_id(filename, scope, "class")
                                     if scope and in_class else None)
                        _emit(node, _text(nn), "method",
                              f"({form} {header})", scope, parent_id=parent_id)
                    return

                if form in _RACKET_DEFINE_FORMS or form in _RACKET_SYNTAX_FORMS:
                    parent_id = (make_symbol_id(filename, scope, "class")
                                 if scope and in_class else None)
                    if kids[1].type == "list":
                        nn = _racket_head_name(kids[1])
                        if nn is not None:
                            kind = "method" if in_class else "function"
                            _emit(node, _text(nn), kind,
                                  f"({form} {_text(kids[1])})", scope,
                                  parent_id=parent_id)
                    elif kids[1].type == "symbol":
                        name = _text(kids[1])
                        if form in _RACKET_SYNTAX_FORMS:
                            # A macro is ALWAYS a function -- it is invoked in
                            # operator position. Never route it through
                            # _value_kind, whose transformer expression
                            # (syntax-rules ...) is not a lambda head and would
                            # therefore squash every macro to `constant`.
                            kind, sig = "function", f"({form} {name})"
                        else:
                            value, annotation = _define_value(form, kids)
                            kind = _value_kind(value, in_class)
                            if kind in ("function", "method"):
                                sig = f"({form} {name} {_lambda_shape(value)})"
                            else:
                                sig = f"({form} {name})"
                            if annotation:
                                sig = f"{sig} : {annotation}"
                        _emit(node, name, kind, sig, scope, parent_id=parent_id)
                    # ⚠ THE rule: return without descending, so an internal
                    # helper `define` inside this body stays invisible.
                    return

                if form == "define-generics" and kids[1].type == "symbol":
                    # ⚠ `(define-generics stack (stack-push s v) ...)` binds
                    # `gen:stack`, `stack?`, `stack/c` and each METHOD -- and
                    # not `stack`. The walker used to emit the bare stem (a
                    # name Racket does not bind, forgiven by a named exemption
                    # in the fidelity harness) and none of the methods, which
                    # are the names callers write. Emitted from the source
                    # the way struct accessors are; all share the form's range.
                    name = _text(kids[1])
                    gen_id = make_symbol_id(filename, f"{scope}::gen:{name}" if scope else f"gen:{name}", "type")
                    _emit(node, f"gen:{name}", "type", f"(define-generics {name})", scope)
                    _emit(node, f"{name}?", "function", f"({name}? v)", scope,
                          parent_id=gen_id, docstring=f"predicate of (define-generics {name})")
                    _emit(node, f"{name}/c", "function", f"({name}/c [method contract] ...)", scope,
                          parent_id=gen_id, docstring=f"contract combinator of (define-generics {name})")
                    skip = 0
                    for i, c in enumerate(kids[2:]):
                        parse_budget.checkpoint()
                        if skip:
                            skip -= 1
                            continue
                        if c.type == "keyword":
                            kw = _text(c)
                            nxt = kids[2:][i + 1] if i + 1 < len(kids[2:]) else None
                            if kw in ("#:defined-predicate", "#:defined-table") and nxt is not None and nxt.type == "symbol":
                                _emit(node, _text(nxt), "function", f"({_text(nxt)} v)", scope,
                                      parent_id=gen_id, docstring=f"{kw[2:]} of (define-generics {name})")
                            # `#:derive-property prop expr` takes two values.
                            skip = 2 if kw == "#:derive-property" else 1
                            continue
                        if c.type == "list":
                            spec = _racket_named(c)
                            if spec and spec[0].type == "symbol":
                                _emit(node, _text(spec[0]), "function", _text(c), scope,
                                      parent_id=gen_id, docstring=f"generic method of (define-generics {name})")
                    return

                if form in _RACKET_NAMED_FORMS and (
                        kids[1].type == "symbol"
                        or (kids[1].type == "list" and _RACKET_NAMED_FORMS[form] == "class")):
                    if kids[1].type == "list":
                        # ⚠ `(define-struct (child parent) (a b))` -- the OLD
                        # supertype form, still the commonest way to write a
                        # struct with a parent in HtDP-era code: 130 uses in 36
                        # collects files, 283 in 66 pkgs files. Requiring a
                        # symbol there yielded NOTHING: not the struct, not its
                        # predicate, not its accessors.
                        header = _racket_named(kids[1])
                        if not header or header[0].type != "symbol":
                            return
                        name = _text(header[0])
                    else:
                        name = _text(kids[1])
                    kind = _RACKET_NAMED_FORMS[form]
                    extra = ""
                    if kind == "class":
                        # First list child (the field list) + keyword children
                        # only, so a `#:methods` body is not dragged in.
                        bits = []
                        if kids[1].type == "list":
                            header = _racket_named(kids[1])
                            if len(header) >= 2 and header[1].type == "symbol":
                                bits.append(_text(header[1]))  # supertype, old form
                        seen_list = False
                        for c in kids[2:]:
                            parse_budget.checkpoint()
                            if c.type == "list" and not seen_list:
                                bits.append(_text(c))
                                seen_list = True
                            elif c.type == "symbol" and not seen_list:
                                bits.append(_text(c))  # supertype
                            elif c.type == "keyword":
                                bits.append(_text(c))
                        extra = (" " + " ".join(bits)) if bits else ""
                    elif len(kids) >= 3:
                        extra = " " + _text(kids[2])
                    _emit(node, name, kind, f"({form} {name}{extra})", scope)
                    if kind == "class":
                        # Racket's struct macros bind accessors, a predicate and
                        # sometimes setters that occur NOWHERE in the file. They
                        # are what callers actually write, so they are
                        # synthesised here and share the struct form's byte
                        # range -- `get_symbol_source("posn-x")` returns the
                        # struct that generates it, which is the honest answer
                        # to "where does this come from".
                        qual = f"{scope}::{name}" if scope else name
                        struct_id = make_symbol_id(filename, qual, "class")
                        for dname, dsig, role, dkind in _racket_struct_derived(
                            form, name, kids, _text
                        ):
                            parse_budget.checkpoint()
                            _emit(node, dname, dkind, dsig, scope,
                                  parent_id=struct_id,
                                  docstring=f"{role} of ({form} {name})")
                    return

                if form in _RACKET_VALUES_FORMS and kids[1].type == "list":
                    names = _racket_named(kids[1])
                    # Rejects `(define-values (a . rest) ...)`, whose binding
                    # list carries a `dot` node.
                    if names and all(c.type == "symbol" for c in names):
                        sig = f"({form} {_text(kids[1])})"
                        # `define-syntaxes` binds macros, and a macro is a
                        # `function` here (same rule as `define-syntax` above).
                        kind = "function" if form == "define-syntaxes" else "constant"
                        for c in names:
                            parse_budget.checkpoint()
                            _emit(node, _text(c), kind, sig, scope)
                    return

                if form in _RACKET_TYPE_HEADER_FORMS:
                    nn = (_racket_head_name(kids[1]) if kids[1].type == "list"
                          else (kids[1] if kids[1].type == "symbol" else None))
                    if nn is not None:
                        _emit(node, _text(nn), "type", f"({form} {_text(kids[1])})", scope)
                    return

                if form == "define-logger" and kids[1].type == "symbol":
                    name = _text(kids[1])
                    logger_id = make_symbol_id(
                        filename, f"{scope}::{name}-logger" if scope else f"{name}-logger", "constant")
                    _emit(node, f"{name}-logger", "constant", f"(define-logger {name})", scope)
                    for level in _RACKET_LOGGER_LEVELS:
                        parse_budget.checkpoint()
                        _emit(node, f"log-{name}-{level}", "function",
                              f"(log-{name}-{level} string-expr)", scope,
                              parent_id=logger_id,
                              docstring=f"{level} logging form of (define-logger {name})")
                    return

                # Project-declared forms, matched AFTER every built-in so a
                # declaration can never shadow real Racket syntax.
                #
                # ⚠ The NAME POSITION is read off the source, not declared: a
                # list second element is a header whose head is the name
                # (`(defstep (check-admin) ...)`), a bare symbol is the name
                # itself (`(defstudy consent ...)`). Measured on one project,
                # `defstep` appears in BOTH shapes, so a declared position
                # would have missed one of them.
                if form in declared:
                    if kids[1].type == "list":
                        nn = _racket_head_name(kids[1])
                    elif kids[1].type == "symbol":
                        nn = kids[1]
                    else:
                        nn = None
                    if nn is not None:
                        parent_id = (make_symbol_id(filename, scope, "class")
                                     if scope and in_class else None)
                        _emit(node, _text(nn), declared[form],
                              f"({form} {_text(kids[1])})", scope,
                              parent_id=parent_id)
                    return

            # Nothing matched. ⚠ Do NOT fall through into the body of an
            # unrecognised form: a `define` inside a macro invocation, a
            # contract combinator or a generics clause is an INTERNAL
            # definition, and emitting it claims an importable binding that
            # does not exist. Only splicing forms keep module scope.
            #
            # ⚠⚠ This guard was deleted once, by an edit that moved the
            # declared-forms block and spliced this away with it. Every test
            # over this path asserted PRESENCE -- that a splicing head IS
            # descended into -- so all of them stayed green while the guard was
            # gone, and only the fidelity corpus noticed: `extra` 0 -> 5,
            # `wrong_span` 0 -> 26. `test_unrecognised_forms_are_not_descended`
            # asserts the absence, which is the direction that was missing.
            if not (kids and kids[0].type == "symbol"
                    and _text(kids[0]) in _RACKET_SPLICING_HEADS):
                return

        for child in node.children:
            parse_budget.checkpoint()
            _walk(child, scope, in_class)

    _walk(tree.root_node)
    _collect_calls(tree.root_node)
    _attribute_calls_to_symbols(symbols, calls)
    return symbols
