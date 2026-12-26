"""What a name in a source file IS, read from the syntax node it sits on.

`plan_refactoring.name_in_use` asks whether a new name is already taken where a
renamed symbol would meet it. A text match cannot answer that: on this
project's own tree, 148 of 886 safe renames came back undecided because the new
name stood in a comment, a docstring or a keyword argument. Line rules cannot
either: `count=1` alone on a line is a binding or an argument depending on a
parenthesis lines above it.

⚠⚠ ONE DIRECTION ONLY. An occurrence is dropped when its node is KNOWN to
neither bind nor read the bare name. Everything else is `BARE`: a node type
nobody listed, an occurrence inside an ERROR node, a language without a
grammar here, a file that does not parse. An unknown that was dropped would
turn into `safe: true`.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, NamedTuple, Optional

from ..word_rule import word_pattern

logger = logging.getLogger(__name__)

#: Binds or reads the bare name, or could.
BARE = "bare"
#: Names a member of something: `x.count`, `@count`, a field in a class body.
MEMBER = "member"
#: The name on the far side of an import, asked for with ``sources``: `helper`
#: in `from .core import helper as h`. It binds nothing in this file.
SOURCE = "source"

_GRAMMARS = frozenset({"python", "javascript", "typescript", "tsx", "ruby", "go", "rust"})

_STRINGS = frozenset({
    "string", "string_content", "string_fragment", "string_literal", "template_string",
    "raw_string_literal", "raw_string_literal_content", "interpreted_string_literal",
    "interpreted_string_literal_content", "heredoc_content", "bare_string", "char_literal",
    "regex", "regex_pattern",
})

_CLASS_NODES = frozenset({
    "class_definition", "class_declaration", "class", "abstract_class_declaration",
    "interface_declaration", "module", "impl_item", "trait_item", "struct_item",
})

_FUNCTION_NODES = frozenset({
    "function_definition", "lambda", "function_declaration", "function_expression",
    "arrow_function", "method_definition", "generator_function_declaration",
    "generator_function", "method", "singleton_method", "function_item",
    "closure_expression", "method_declaration", "func_literal",
})

#: The owner of a member of a class nothing names. It could be any class.
UNNAMED = "?"

_SELF_WORDS = frozenset({"self", "cls", "this", "super", "Self"})


class Occurrence(NamedTuple):
    line: int
    kind: str
    #: Is this the name in a definition (`def NAME`, `const NAME =`)?
    defines: bool = False
    #: MEMBER only. The type it is known to belong to, `""` for an object whose
    #: type nothing here names (`other.count`).
    owner: Optional[str] = None
    #: BARE only. The class whose body directly holds it, if one does.
    class_body: Optional[str] = None
    #: Python, BARE only: this occurrence means the module-level (or built-in)
    #: name, by the scope Python resolves it in. A local, a parameter and a name
    #: an enclosing function binds do not.
    module_name: bool = False
    #: ... and it is what binds that name there: an import, a `def`, an `=`.
    binds_module: bool = False
    #: Ruby, BARE only: ``local`` where the method binds the name (a variable, a
    #: parameter), ``call`` where nothing does, so the bare word is a method call.
    #: None for anything that is not a plain word (`:count`).
    ruby: Optional[str] = None
    #: Ruby: ``local``, but where nothing has bound it yet, so it is a call.
    unbound: bool = False
    #: MEMBER only: read on `self` (`this`), so it is this class's own.
    on_self: bool = False
    #: False when no node could be read: no tree, or an ERROR node.
    certain: bool = True
    #: Where the name starts in the text, in characters.
    at: int = -1
    #: What a MEMBER is read from (`a.b` in `a.b.NAME`) or a SOURCE is taken
    #: from (`./core`), with no spaces; None when it is long, `""` for a member
    #: where it is declared.
    origin: Optional[str] = None
    #: Where that receiver, or the object a SOURCE is taken from, starts, in bytes.
    origin_at: int = -1
    #: Where the name starts, in bytes.
    byte: int = -1
    #: Ruby, with ``sources``: the side a call here is answered on, ``object`` or
    #: ``class``; None where a block may run on something else, or none is known.
    side: Optional[str] = None
    #: BARE, but it may only spell a key: `T{NAME: 1}` in Go where `T` is
    #: declared in another file, `{ NAME: }` in Ruby. With ``sources``, also the
    #: MEMBER that a JavaScript `{ NAME: x }` writes.
    maybe_key: bool = False


def occurrences(text: str, language: str, name: str, sources: bool = False, root=None) -> list[Occurrence]:
    """Every occurrence of *name* in *text* that could matter to a rename, in order.

    ``sources``: also the import sources, as :data:`SOURCE`. ``root``: the
    file's tree, when the caller has it.
    """
    matches = list(re.finditer(word_pattern(name), text))
    if not matches:
        return []
    root = root or _parse(text, language)
    broken: dict[Any, Any] = {}
    structs = _go_structs(root) if language == "go" and root is not None else {}
    out: list[Occurrence] = []
    bare: list[tuple[int, Any]] = []
    line, seen, byte = 1, 0, 0
    for m in matches:
        gap = text[seen:m.start()]
        line += gap.count("\n")
        byte += len(gap.encode("utf-8", "replace"))
        seen = m.start()
        if root is None or _is_deep(root, byte):
            out.append(Occurrence(line, BARE, certain=False, at=m.start()))
            continue
        size = len(m.group().encode("utf-8", "replace"))
        occ = _source(root, byte, byte + size, line, broken) if sources else None
        occ = occ or _classify(root, byte, byte + size, language, line, broken, structs)
        if occ is not None:
            occ = occ._replace(at=m.start(), byte=byte)
            if occ.kind == BARE and occ.certain:
                bare.append((len(out), root.descendant_for_byte_range(byte, byte + size)))
            out.append(occ)
    if language == "python":
        for (i, _node), found in zip(bare, _python_scopes([node for _i, node in bare])):
            out[i] = out[i]._replace(module_name=found[0], binds_module=found[1])
    if language == "ruby" and sources and root is not None:
        sides: dict[int, Optional[str]] = {}
        out = [
            occ._replace(side=_ruby_side(root.descendant_for_byte_range(occ.byte, occ.byte + 1), sides))
            if occ.certain else occ for occ in out
        ]
    if language == "ruby":
        for (i, node), found in zip(bare, _ruby_roles([n for _i, n in bare], name)):
            out[i] = out[i]._replace(ruby=found[0], unbound=found[1], maybe_key=node.type == "hash_key_symbol")
    return out


def _parse(text: str, language: str):
    """The root node, or None when the file cannot be read as a tree."""
    from ..parser import parse_budget  # noqa: PLC0415
    from ..parser.grammar_pack import get_parser  # noqa: PLC0415
    from ..parser.languages import LANGUAGE_REGISTRY  # noqa: PLC0415

    if language not in _GRAMMARS:
        return None
    try:
        with parse_budget.armed(language, len(text)):
            parser = get_parser(LANGUAGE_REGISTRY[language].ts_language)
            return parser.parse(text.encode("utf-8", "replace")).root_node
    except Exception:
        logger.debug("no syntax tree for a %s file; every match counts", language, exc_info=True)
        return None


def _text(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _field_of(node) -> Optional[str]:
    parent = node.parent
    if parent is None:
        return None
    # ⚠ Asked once per occurrence, and a walk over the children for each made a
    # list of one name quadratic. The cursor steps over whole runs of siblings.
    cursor = parent.walk()
    if cursor.goto_first_child_for_byte(node.start_byte) is not None and cursor.node.id == node.id:
        return cursor.field_name
    for i, child in enumerate(parent.children):
        if child.id == node.id:
            return parent.field_name_for_child(i)
    return None


#: How far down a tree a name is read. A node finds its parent by a walk from
#: the root, so `x.count().count()...` a few thousand long took minutes.
_DEEP = 250


def _is_deep(root, byte: int) -> bool:
    cursor = root.walk()
    for _ in range(_DEEP):
        if cursor.goto_first_child_for_byte(byte) is None:
            return False
    return True


def _is_broken(node, broken: dict[Any, Any]) -> bool:
    """Is *node* in a part of the file that did not parse?

    ``broken`` holds the answer for every node passed on the way, so names
    nested in each other cost one walk between them.
    """
    path, answer = [], False
    while node is not None and node.id not in broken:
        path.append(node.id)
        if node.type == "ERROR" or node.is_missing:
            answer = True
            break
        node = node.parent
    else:
        answer = broken[node.id] if node is not None else False
    broken.update(dict.fromkeys(path, answer))
    return answer


#: The longest receiver whose text is read.
_LONG = 300


def _origin(node) -> Optional[str]:
    if node is None or node.end_byte - node.start_byte > _LONG:
        return None
    return re.sub(r"\bawait\s+|\s+", "", _text(node)).replace("?.", ".")


def _source(root, lo: int, hi: int, line: int, broken: dict[Any, Any]) -> Optional[Occurrence]:
    """The occurrence as an import source, or None when it is not one."""
    node = root.descendant_for_byte_range(lo, hi)
    parent = node.parent if node is not None else None
    if parent is None or _is_broken(node, broken):
        return None
    field = _field_of(node)
    if parent.type in ("import_specifier", "export_specifier"):
        if field != "name" or parent.child_by_field_name("alias") is None:
            return None
        up = parent
        while up is not None and up.type not in ("import_statement", "export_statement"):
            up = up.parent
        source = up.child_by_field_name("source") if up is not None else None
        return Occurrence(line, SOURCE, origin=(_origin(source) or "").strip("'\"")) if source is not None else None
    if parent.type == "dotted_name" and parent.parent is not None and parent.parent.type == "aliased_import":
        statement = parent.parent.parent
        if _field_of(parent) != "name" or statement is None or statement.type != "import_from_statement":
            return None
        return Occurrence(line, SOURCE, origin=_origin(statement.child_by_field_name("module_name")))
    if parent.type == "pair_pattern" and field == "key":
        # `const { NAME: x } = core`, or `= require("./core")`
        up = parent.parent.parent if parent.parent is not None else None
        value = up.child_by_field_name("value") if up is not None and up.type == "variable_declarator" else None
        if value is not None and value.type == "await_expression" and value.named_children:
            value = value.named_children[0]
        if value is None:
            return None
        return Occurrence(line, SOURCE, origin=_origin(value), origin_at=value.start_byte)
    if parent.type == "pair" and field == "key" and node.type == "property_identifier":
        return Occurrence(line, MEMBER, origin="", maybe_key=True)  # `{ NAME: x }`, where it is written
    if parent.type == "nested_type_identifier" and field == "name":
        # `core.NAME` where a type is written. ⚠ The clash check asks without
        # ``sources`` and counts it as the bare name, which is the careful side there.
        module = parent.child_by_field_name("module")
        return Occurrence(line, MEMBER, origin=_origin(module), origin_at=module.start_byte)
    return None


def _classify(
    root, lo: int, hi: int, language: str, line: int, broken: dict[Any, Any], structs: dict[str, bool]
) -> Optional[Occurrence]:
    node = root.descendant_for_byte_range(lo, hi)
    if node is None or _is_broken(node, broken):
        return Occurrence(line, BARE, certain=False)

    kind = node.type
    if "comment" in kind:
        return None
    if kind in _STRINGS:
        # `println!("{count}")` reads the variable, and the grammar has no node for it.
        if language == "rust" and _in_format_braces(node, lo):
            return Occurrence(line, BARE)
        if language == "go" and _go_import_binds(node, lo, hi):
            return Occurrence(line, BARE)
        return None

    parent = node.parent
    ptype = parent.type if parent is not None else ""
    field = _field_of(node)

    if ptype == "keyword_argument" and field == "name":
        return None
    if ptype == "keyword_pattern" and parent.children[0].id == node.id:
        return None  # `case Point(count=x)`
    if _is_import_source(node, field):
        return None
    if _is_object_key(node, field, language):
        return None
    if language == "go" and ptype == "literal_element":
        is_key = _go_struct_key(parent, structs)
        if is_key is not False:
            return Occurrence(line, BARE, maybe_key=True) if is_key is None else None

    if kind in ("instance_variable", "class_variable"):
        return Occurrence(line, MEMBER, owner=_enclosing_class(node, language, broken))
    receiver = _receiver(node, field, language)
    if receiver is not None:
        return Occurrence(
            line, MEMBER, owner=_receiver_owner(node, receiver, language, broken),
            on_self=_text(receiver) in _SELF_WORDS and (node.start_byte, node.end_byte) == (lo, hi),
            origin=_origin(receiver), origin_at=receiver.start_byte,
        )
    if kind in ("property_identifier", "private_property_identifier", "field_identifier"):
        # A field or method name where it is declared, or a key.
        return Occurrence(line, MEMBER, owner=_enclosing_class(node, language, broken), origin="")
    if (
        ptype in ("required_parameter", "optional_parameter")
        and any(c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in parent.children)
    ):
        # `constructor(private count: number)` declares a field.
        return Occurrence(line, BARE, class_body=_enclosing_class(node, language, broken))

    return Occurrence(
        line,
        BARE,
        defines=(field == "name" and ptype not in ("aliased_import", "import_specifier"))
        or (field == "left" and ptype.startswith("assignment")),
        class_body=_direct_class(node, language, broken),
    )


def _in_format_braces(node, lo: int) -> bool:
    before = node.text[: lo - node.start_byte].replace(b"{{", b"").replace(b"}}", b"")
    return before.rfind(b"{") > before.rfind(b"}")


def _go_import_binds(node, lo: int, hi: int) -> bool:
    """`import "sort"` binds `sort` in the file, and only the path spells it.

    ⚠ The package's real name is in its own source, which is not here. The name
    is taken from the path by the usual rules (`math/rand/v2` is `rand`,
    `gopkg.in/yaml.v3` is `yaml`, `go-yaml` could be `yaml`), so a hit means
    "may be taken". A path that spells nothing like the name is caught where
    the file uses it (:func:`go_package_use`).
    """
    spec = node
    while spec is not None and spec.type != "import_spec":
        spec = spec.parent
    if spec is None or spec.child_by_field_name("name") is not None:
        return False
    path = _text(spec.child_by_field_name("path")).strip('"`')
    parts = path.split("/")
    if len(parts) > 1 and re.fullmatch(r"v\d+", parts[-1]):
        parts.pop()
    word = node.text[lo - node.start_byte: hi - node.start_byte].decode("utf-8", "replace")
    last = re.sub(r"\.v\d+$", "", parts[-1])
    # The last match in the path is the one that stands for the segment.
    tail = node.text[hi - node.start_byte:].decode("utf-8", "replace").strip('"`')
    return word in re.split(r"[-.]", last) and "/" not in re.sub(r"/v\d+$", "", tail)


def go_dot_import(text: str) -> Optional[int]:
    """The line of the first `import . "x"`: it puts every exported name of x in the file."""
    m = re.search(r"""^[ \t]*(?:import[ \t]+)?\.[ \t]*["`]""", text, re.M)
    return text.count("\n", 0, m.start()) + 1 if m else None


def go_package_use(text: str, name: str) -> Optional[int]:
    """The first line where a Go file uses *name* as a package no path spells.

    `odd.Do()` with nothing in the function, or at the top of the file, called
    `odd`: the package behind some import has that name. None when the file has
    no import that could be it.
    """
    if not re.search(word_pattern(name) + r"\s*\.", text) or not re.search(r"^[ \t]*import\b", text, re.M):
        return None
    root = _parse(text, "go")
    if root is None:
        return None
    raw = text.encode("utf-8", "replace")
    nodes = []
    for m in re.finditer(word_pattern(name).encode("utf-8"), raw):
        node = root.descendant_for_byte_range(m.start(), m.end())
        if node is not None and node.type in ("identifier", "package_identifier"):
            nodes.append(node)
    used, bound = [], set()
    for node in nodes:
        kind, field = node.parent.type if node.parent else "", _field_of(node)
        if (kind == "selector_expression" and field == "operand") or kind == "qualified_type":
            used.append(node)
        elif kind in ("parameter_declaration", "var_spec", "const_spec", "expression_list", "range_clause",
                      "variadic_parameter_declaration", "function_declaration", "receive_statement",
                      "type_switch_statement"):
            bound.add(_go_function(node))
    for node in used:
        if _go_function(node) not in bound and None not in bound:
            return node.start_point[0] + 1
    return None


def _go_function(node) -> Optional[int]:
    up = node.parent
    while up is not None:
        if up.type in ("function_declaration", "method_declaration"):
            return up.id if _field_of(node) != "name" or node.parent.id != up.id else None
        up = up.parent
    return None


def _is_import_source(node, field: Optional[str]) -> bool:
    """The name on the far side of an import: `import NAME as x`, `from NAME import x`."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "import_specifier":
        return field == "name" and parent.child_by_field_name("alias") is not None
    if parent.type != "dotted_name":
        return False
    statement = parent.parent
    if statement is None or statement.type not in (
        "aliased_import", "import_statement", "import_from_statement", "relative_import",
    ):
        return False
    if statement.type == "aliased_import":
        return _field_of(parent) == "name"
    if statement.type == "relative_import" or _field_of(parent) == "module_name":
        return True
    # `import os.count` binds `os`.
    return parent.children[0].id != node.id


def _is_object_key(node, field: Optional[str], language: str) -> bool:
    parent = node.parent
    if parent is None:
        return False
    if parent.type in ("pair", "pair_pattern") and field == "key":
        if language == "python":
            return False  # `{count: 1}` reads `count`
        # Ruby's `{ count: }` reads it too.
        return parent.child_by_field_name("value") is not None
    if parent.type in ("field_initializer", "field_pattern") and node.type == "field_identifier":
        return True
    return False


def _go_structs(root) -> dict[str, bool]:
    """Each type the file declares at its top, and whether it is a struct."""
    out = {}
    for top in root.children:
        for spec in top.children if top.type == "type_declaration" else ():
            if spec.type == "type_spec":
                body = spec.child_by_field_name("type")
                out[_text(spec.child_by_field_name("name"))] = body is not None and body.type == "struct_type"
    return out


def _go_struct_key(element, structs: dict[str, bool]) -> Optional[bool]:
    """Is the element the KEY of a struct literal? None when nothing here says.

    `T{count: 1}` names a field when T is a struct and READS `count` when T is
    a map, and the two parse alike. Only the declaration of T settles it, and
    that may be in another file.
    """
    keyed = element.parent
    if keyed is None or keyed.type != "keyed_element" or keyed.children[0].id != element.id:
        return False
    literal = keyed.parent.parent if keyed.parent is not None else None
    if literal is None or literal.type != "composite_literal":
        return None  # `[]T{{count: 1}}`: the type is written further out
    kind = literal.child_by_field_name("type")
    if kind is None:
        return None
    if kind.type == "struct_type":
        return True
    if kind.type in ("map_type", "slice_type", "array_type", "implicit_length_array_type"):
        return False
    return structs.get(_text(kind)) if kind.type == "type_identifier" else None


def _receiver(node, field: Optional[str], language: str):
    """The node left of the "." (or `::`), or None when nothing is."""
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "attribute" and field == "attribute":
        return parent.child_by_field_name("object")
    if parent.type == "member_expression" and field == "property":
        return parent.child_by_field_name("object")
    if parent.type == "selector_expression" and field == "field":
        return parent.child_by_field_name("operand")
    if parent.type == "field_expression" and field == "field":
        return parent.child_by_field_name("value")
    if parent.type in ("scoped_identifier", "scoped_type_identifier") and field == "name":
        above = parent.parent
        while above is not None and above.type in ("scoped_use_list", "use_list", "use_as_clause"):
            above = above.parent
        if above is not None and above.type == "use_declaration":
            # `use m::count;` binds it; `use m::count as c;` does not.
            return parent if parent.parent.type == "use_as_clause" else None
        return parent.child_by_field_name("path")
    if parent.type == "call" and language == "ruby" and field == "method":
        return parent.child_by_field_name("receiver")
    if parent.type == "token_tree" and language == "rust":
        # A macro's arguments are bare tokens: `println!("{}", x.count)`.
        dot = node.prev_sibling
        if dot is not None and dot.type in (".", "::"):
            return dot.prev_sibling or dot
    return None


def _receiver_owner(node, receiver, language: str, known: dict[Any, Any]) -> str:
    word = _text(receiver)
    if word.startswith("super("):
        word = "super"
    if language == "go":
        method = _climb(node, known, "method", lambda up: (up,) if up.type == "method_declaration" else None)
        name, owner = _go_receiver(method)
        return owner if word and word == name else word
    if word in _SELF_WORDS:
        return _enclosing_class(node, language, known) or ""
    return word if re.fullmatch(r"\w+", word) else ""


def _go_receiver(method) -> tuple[str, str]:
    spec = method.child_by_field_name("receiver") if method is not None else None
    m = re.match(r"\(\s*(\w+)\s+\*?\s*(\w+)", _text(spec))
    return (m.group(1), m.group(2)) if m else ("", "")


def _climb(node, known: dict[Any, Any], asked: str, answer: Callable[[Any], Optional[tuple]]):
    """What *answer* first gives, as a one-tuple, for a node around *node*; None when none does.

    Every node passed on the way keeps it in *known*: a step up costs a walk
    from the root, so many names at the bottom of one deep tree took minutes.
    """
    path, got, up = [], None, node.parent
    while up is not None:
        key = asked, up.id
        if key in known:
            got = known[key]
            break
        path.append(key)
        got = answer(up)
        if got is not None:
            break
        up = up.parent
    known.update(dict.fromkeys(path, got))
    return got[0] if got else None


def _enclosing_class(node, language: str, known: dict[Any, Any]) -> Optional[str]:
    def answer(up) -> Optional[tuple]:
        if language == "go":
            if up.type == "method_declaration":
                return (_go_receiver(up)[1] or None,)
            if up.type == "type_spec":
                return (_text(up.child_by_field_name("name")) or None,)
        elif up.type in _CLASS_NODES and up.parent is not None:
            return (_class_name(up),)
        return None

    return _climb(node, known, "class", answer)


def _class_name(node) -> str:
    """The class's own name, :data:`UNNAMED` for a class that has none."""
    name = node.child_by_field_name("type" if node.type == "impl_item" else "name")
    if name is None and node.parent.type == "variable_declarator":
        name = node.parent.child_by_field_name("name")  # `const Store = class { ... }`
    words = re.findall(r"\w+", _text(name).split("<", 1)[0])
    return words[-1] if words else UNNAMED


def _direct_class(node, language: str, known: dict[Any, Any]) -> Optional[str]:
    """The class whose body holds *node* with no function between them."""

    def answer(up) -> Optional[tuple]:
        if up.type in _FUNCTION_NODES:
            return (None,)
        return (_class_name(up),) if up.type in _CLASS_NODES and up.parent is not None else None

    return _climb(node, known, "class body", answer)


# ── Is a bare Ruby word a local or a call? ────────────────────────────────

_RUBY_SCOPES = frozenset({"method", "singleton_method", "class", "module", "singleton_class", "program"})
#: What a name bound inside is not seen outside of.
_RUBY_HOLDS = frozenset({"block", "do_block", "lambda"})
_RUBY_BINDERS = frozenset({
    "left_assignment_list", "rest_assignment", "destructured_left_assignment", "method_parameters",
    "block_parameters", "lambda_parameters", "destructured_parameter", "exception_variable",
    "splat_parameter", "hash_splat_parameter", "block_parameter", "array_pattern", "find_pattern",
    "as_pattern", "in_clause", "alternative_pattern",
})


def _ruby_roles(nodes: list, name: str) -> list[tuple[Optional[str], bool]]:
    """``(local, call or None, is it read where nothing has bound it)`` for each occurrence of ONE name.

    Ruby reads a bare word as the local when the method assigned it earlier and
    as a method call otherwise. The order is not asked: a word that is a local
    anywhere in the method is `local` there, and the second answer says where
    Ruby would call the method all the same: before the first binding, or
    outside the block that has it. `name?` is another method's name.
    """
    placed = []
    bound = set()
    known: dict[Any, Any] = {}
    first: dict[int, int] = {}  # method or block -> where it binds the name first

    def around(node, kinds):
        return _climb(node, known, "in " + kinds[0], lambda up: (up,) if up.type in kinds[1] or up.parent is None else None)

    for node in nodes:
        scope, near = around(node, ("method", _RUBY_SCOPES)), around(node, ("block", _RUBY_SCOPES | _RUBY_HOLDS))
        key = scope.id if scope is not None else None
        placed.append((node, key, near))
        kind, field = node.parent.type if node.parent else "", _field_of(node)
        if (
            kind in _RUBY_BINDERS
            or (kind in ("assignment", "operator_assignment") and field == "left")
            or (kind in ("optional_parameter", "keyword_parameter") and field == "name")
            or (kind == "for" and field == "pattern")
        ):
            bound.add(key)
            if near is not None:
                first.setdefault(near.id, node.start_byte)

    earliest: dict[int, float] = {}

    def since(near) -> float:
        """Where a name read in *near* is bound first, there or in a block around it."""
        path, here = [], near
        while here is not None and here.id not in earliest:
            path.append(here.id)
            here = around(here, ("block", _RUBY_SCOPES | _RUBY_HOLDS)) if here.type in _RUBY_HOLDS else None
        found = earliest[here.id] if here is not None else float("inf")
        for one in reversed(path):
            found = earliest[one] = min(found, first.get(one, float("inf")))
        return found

    def role(node, key) -> Optional[str]:
        kind = node.type
        if kind not in ("identifier", "hash_key_symbol") or _text(node) != name:
            return None  # `{ count: }` reads `count` too
        if node.parent.type == "call" and _field_of(node) == "method":
            return "call"  # `count(2)` is one whatever `count` holds
        return "local" if key in bound else "call"

    out = []
    for node, key, near in placed:
        its = role(node, key)
        out.append((its, its == "local" and node.start_byte < since(near)))
    return out


#: Ruby's own methods whose block runs where it is written. ⚠ A list of what is
#: known, not of what is not: `instance_eval`, `Class.new`, `configure do` and any
#: other may run it on another object, and nothing at the call says so.
_RUBY_PLAIN = frozenset({
    "all?", "any?", "bsearch", "catch", "chunk_while", "collect", "collect_concat", "count", "cycle", "delete_if",
    "detect", "downto", "drop_while", "each", "each_char", "each_cons", "each_entry", "each_index", "each_key",
    "each_line", "each_pair", "each_slice", "each_value", "each_with_index", "each_with_object", "fetch",
    "filter", "filter_map", "find", "find_all", "find_index", "flat_map", "foreach", "group_by", "gsub", "gsub!",
    "index", "inject", "keep_if", "lambda", "loop", "map", "map!", "max", "max_by", "min", "min_by", "minmax_by",
    "none?", "one?", "open", "partition", "proc", "reduce", "reject", "reject!", "reverse_each", "rindex", "select",
    "select!", "slice_when", "sort", "sort!", "sort_by", "sort_by!", "step", "sub", "sub!", "sum", "synchronize",
    "take_while", "tap", "then", "times", "to_h", "transaction", "transform_keys", "transform_values", "uniq",
    "upto", "with_index", "with_object", "yield_self", "zip",
})
_RUBY_BLOCKS = frozenset({"block", "do_block"})


def _ruby_side(node, known: dict[int, Optional[str]]) -> Optional[str]:
    """``object`` when `self` at *node* is an object of the class around it, ``class`` when it is the class."""
    start = node.parent if node is not None else None
    if start is None:
        return None
    # ``body``: straight in a class body, where a block may run on anything.
    path, last, found, up = [], -1, None, start
    while up is not None:
        if up.id in known:
            found = known[up.id]
            break
        path.append(up.id)
        if up.type in _RUBY_BLOCKS:
            last = len(path) - 1
            call = up.parent
            if call is not None and call.type == "call" and _text(call.child_by_field_name("method")) not in _RUBY_PLAIN:
                break
        else:
            answer = _ruby_self(up)
            if answer is not None:
                found = answer[0]
                break
        up = up.parent
    for i, one in enumerate(path):
        known[one] = None if found == "body" and i <= last else found
    return "class" if known[start.id] == "body" else known[start.id]


def _ruby_self(up) -> Optional[tuple[Optional[str]]]:
    """What `self` is in *up*, as a one-tuple; None when a node further out says."""
    kind = up.type
    if kind == "singleton_method":
        return ("class" if _text(up.child_by_field_name("object")) == "self" else None,)
    if kind == "method":
        holder = up.parent
        while holder is not None:
            if holder.type in ("class", "module"):
                return ("object",)
            if holder.type == "singleton_class":
                return ("class" if _text(holder.child_by_field_name("value")) == "self" else None,)
            if holder.type in _RUBY_BLOCKS or holder.type in ("method", "singleton_method"):
                break
            holder = holder.parent
        return (None,)
    if kind in ("class", "module"):
        return ("body",)
    return (None,) if kind == "singleton_class" else None


# ── Which scope a Python name means ───────────────────────────────────────

_COMPREHENSIONS = frozenset({
    "list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression",
})
_PATTERNS = frozenset({
    "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern",
    "dictionary_splat_pattern", "tuple", "list", "parenthesized_expression",
})
_STAR_IMPORT = re.compile(r"^[ \t]*from\s+\S+\s+import\s*\(?\s*\*", re.M)


def star_import(text: str) -> bool:
    """Does the file bind names nothing in it spells?"""
    return _STAR_IMPORT.search(text) is not None


def _python_scopes(nodes: list) -> list[tuple[bool, bool]]:
    """``(means the module-level name, binds it there)`` for each occurrence of ONE name."""
    placed = []
    roles: dict[int, set[str]] = {}
    above: dict[int, Any] = {}
    for node in nodes:
        role = _python_role(node)
        scope = _python_scope(node, above)
        if role == "walrus":
            # `[(n := f(x)) for x in xs]` binds n outside the comprehension.
            while scope.type in _COMPREHENSIONS:
                scope = _python_scope(scope, above)
            role = "bind"
        roles.setdefault(scope.id, set()).add(role)
        placed.append((scope, role))
    out = []
    known: dict[int, bool] = {}
    for scope, role in placed:
        if scope.id not in known:
            known[scope.id] = _means_module(scope, roles, above)
        module = known[scope.id]
        out.append((module, module and role == "bind"))
    return out


def _means_module(scope, roles: dict[int, set[str]], above: dict[int, Any]) -> bool:
    here, first = scope, True
    while here.parent is not None:
        known = roles.get(here.id, ())
        if "global" in known:
            return True
        # A class body's names are seen in that body only.
        if "bind" in known and (first or here.type != "class_definition"):
            return False
        here, first = _python_scope(here, above), False
    return True


_PY_PARAMETERS = frozenset({"default_parameter", "typed_default_parameter", "typed_parameter"})
_PY_SCOPING = _PY_PARAMETERS | _COMPREHENSIONS | {"function_definition", "lambda", "class_definition"}


def _python_next(node, above: dict[int, Any]) -> tuple:
    """``(child, up)`` for the first node around *node* that says anything of scopes, or the root.

    *above* keeps it for each node passed, so names deep in brackets share one climb.
    """
    path, child, up = [], node, node.parent
    while up is not None:
        if child.id in above:
            child, up = above[child.id]
            break
        path.append(child.id)
        if up.type in _PY_SCOPING or up.parent is None:
            break
        child, up = up, up.parent
    above.update(dict.fromkeys(path, (child, up)))
    return child, up


def _python_scope(node, above: dict[int, Any]):
    """The scope *node* is evaluated in: a function, lambda, class, comprehension or the module."""
    child, up = _python_next(node, above)
    outside = False  # inside a parameter's default or annotation
    while up is not None:
        kind = up.type
        if kind in _PY_PARAMETERS:
            outside = outside or child.type == "type" or _field_of(child) == "value"
        elif kind in ("function_definition", "lambda"):
            field = _field_of(child)
            if field not in ("name", "return_type") and not (field == "parameters" and outside):
                return up
            outside = False
        elif kind == "class_definition":
            if _field_of(child) == "body":
                return up
        elif kind in _COMPREHENSIONS:
            # The first iterable is evaluated before the comprehension's scope exists.
            if not (
                child.type == "for_in_clause" and _is_first_clause(up, child)
                and _within(node, child.child_by_field_name("right"))
            ):
                return up
        elif up.parent is None:
            return up
        child, up = _python_next(up, above)
    return child


def _is_first_clause(comprehension, clause) -> bool:
    # ⚠ The first few children only: a list of them all, for each name, was quadratic.
    for i in range(min(comprehension.named_child_count, 8)):
        child = comprehension.named_child(i)
        if child.type == "for_in_clause":
            return child.id == clause.id
    return False


def _within(node, outer) -> bool:
    return outer is not None and outer.start_byte <= node.start_byte and node.end_byte <= outer.end_byte


def _python_role(node) -> str:
    """``bind``, ``walrus``, ``global``, ``nonlocal`` or ``read``."""
    child, up = node, node.parent
    while up is not None and up.type in _PATTERNS:
        child, up = up, up.parent
    if up is None:
        return "read"
    kind, field = up.type, _field_of(child)
    if kind in ("global_statement", "nonlocal_statement"):
        return kind.split("_", 1)[0]
    if kind in ("assignment", "augmented_assignment", "for_statement", "for_in_clause") and field == "left":
        return "bind"
    if kind == "named_expression" and field == "name":
        return "walrus"
    if kind in ("parameters", "lambda_parameters", "as_pattern_target", "delete_statement", "splat_pattern"):
        return "bind"
    if kind == "typed_parameter" and child.type != "type":
        return "bind"
    if field == "name" and kind in (
        "default_parameter", "typed_default_parameter", "function_definition", "class_definition",
    ):
        return "bind"
    if kind == "aliased_import" and field == "alias":
        return "bind"
    if kind == "as_pattern" and up.children[-1].id == child.id:
        return "bind"  # `case Point() as count`
    if kind == "dotted_name" and up.parent is not None:
        return "bind" if up.parent.type in ("import_statement", "import_from_statement", "case_pattern") else "read"
    return "read"
