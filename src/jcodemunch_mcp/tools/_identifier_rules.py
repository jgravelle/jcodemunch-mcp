"""Is a proposed name a legal identifier in the symbol's language?

``check_rename_safe`` answered ``safe: true`` for ``helper`` -> ``class`` in
Python: it checks collisions, and a reserved word collides with nothing in the
index. A rename to that name breaks the file the moment it is applied.

Only languages with a list here are checked. For any other language the answer
is ``not_checked``, and the rename result then claims no more than that no
collision was found. Contextual and soft keywords (Python ``match``, Java
``record``, Kotlin ``data``) are legal identifiers and are not listed.
"""

from __future__ import annotations

import keyword
import re
from typing import Optional

from ..parser.symbols import MEMBER_KINDS

_JS = frozenset(
    "break case catch class const continue debugger default delete do else enum "
    "export extends false finally for function if implements import in instanceof "
    "interface let new null package private protected public return static super "
    "switch this throw true try typeof var void while with yield await".split()
)

_C = frozenset(
    "auto break case char const continue default do double else enum extern float "
    "for goto if inline int long register restrict return short signed sizeof "
    "static struct switch typedef union unsigned void volatile while _Bool "
    "_Complex _Imaginary _Alignas _Alignof _Atomic _Generic _Noreturn "
    "_Static_assert _Thread_local alignas alignof bool constexpr false nullptr "
    "static_assert thread_local true typeof typeof_unqual".split()
)

_RESERVED: dict[str, frozenset] = {
    "python": frozenset(keyword.kwlist),
    "javascript": _JS,
    "typescript": _JS,
    "tsx": _JS,
    "java": frozenset(
        "abstract assert boolean break byte case catch char class const continue "
        "default do double else enum extends final finally float for goto if "
        "implements import instanceof int interface long native new package "
        "private protected public return short static strictfp super switch "
        "synchronized this throw throws transient try void volatile while true "
        "false null _".split()
    ),
    "go": frozenset(
        "break case chan const continue default defer else fallthrough for func go "
        "goto if import interface map package range return select struct switch "
        "type var _".split()
    ),
    "rust": frozenset(
        "as break const continue crate else enum extern false fn for if impl in let "
        "loop match mod move mut pub ref return self Self static struct super trait "
        "true type unsafe use where while async await dyn abstract become box do "
        "final macro override priv typeof unsized virtual yield try gen _".split()
    ),
    "csharp": frozenset(
        "abstract as base bool break byte case catch char checked class const "
        "continue decimal default delegate do double else enum event explicit "
        "extern false finally fixed float for foreach goto if implicit in int "
        "interface internal is lock long namespace new null object operator out "
        "override params private protected public readonly ref return sbyte "
        "sealed short sizeof stackalloc static string struct switch this throw "
        "true try typeof uint ulong unchecked unsafe ushort using virtual void "
        "volatile while".split()
    ),
    "kotlin": frozenset(
        "as break class continue do else false for fun if in interface is null "
        "object package return super this throw true try typealias typeof val var "
        "when while".split()
    ),
    "c": _C,
    "cpp": _C
    | frozenset(
        "and and_eq asm bitand bitor catch char8_t char16_t char32_t class co_await "
        "co_return co_yield compl concept const_cast consteval constinit decltype "
        "delete dynamic_cast explicit export friend mutable namespace new noexcept "
        "not not_eq operator or or_eq private protected public reinterpret_cast "
        "requires static_cast template this throw try typeid typename using "
        "virtual wchar_t xor xor_eq".split()
    ),
}

_WORD = re.compile(r"[^\W\d]\w*\Z")
_WORD_OR_DOLLAR = re.compile(r"(?:[^\W\d]|\$)(?:\w|\$)*\Z")
_KOTLIN_QUOTED = re.compile(r"`[^`\r\n.;:/\\\[\]<>]+`\Z")
_DOLLAR_LANGUAGES = frozenset({"javascript", "typescript", "tsx", "java"})
_JS_LANGUAGES = frozenset({"javascript", "typescript", "tsx"})

#: A prefix that makes a reserved word a name, and the words it cannot.
_ESCAPES = {
    "csharp": ("@", frozenset()),
    "rust": ("r#", frozenset({"self", "Self", "super", "crate", "_"})),
}


def check_identifier(
    name: str, language: Optional[str], sym: Optional[dict] = None
) -> tuple[str, Optional[str]]:
    """``(validity, reason)``: ``valid``, ``invalid`` or ``not_checked``.

    ``reason`` names why an invalid name is invalid: ``reserved_word``,
    ``not_an_identifier``, ``the_constructor`` or ``needless_escape``.
    ``sym`` is the symbol to be renamed: a JavaScript or TypeScript member may
    carry names a variable may not. Without it the variable's rule applies.
    """
    rules = _RESERVED.get(language or "")
    if rules is None:
        return "not_checked", None
    if language in _JS_LANGUAGES and sym and _is_js_member(sym):
        return _js_member_name(name, sym, rules)
    escape = _ESCAPES.get(language or "")
    if escape and name.startswith(escape[0]):
        word = name[len(escape[0]):]
        if word in escape[1] or not _WORD.match(word):
            return "invalid", "not_an_identifier"
        # `@foo` IS `foo`, so a collision with `foo` would go unseen.
        return ("valid", None) if word in rules else ("invalid", "needless_escape")
    if language == "kotlin" and _KOTLIN_QUOTED.match(name):
        return "not_checked", None  # the backticks belong to the use, not the name
    if language == "python":
        legal = name.isidentifier()
    elif language in _DOLLAR_LANGUAGES:
        legal = bool(_WORD_OR_DOLLAR.match(name))
    else:
        legal = bool(_WORD.match(name))
    if not legal:
        return "invalid", "not_an_identifier"
    if name in rules or (language == "kotlin" and not name.strip("_")):
        return "invalid", "reserved_word"
    return "valid", None


def _is_js_member(sym: dict) -> bool:
    """Is it reached through a "."? ``exports.remove = function () {}`` is
    indexed as a plain function, and only its signature shows the property."""
    if sym.get("kind") in MEMBER_KINDS:
        return True
    left = str(sym.get("signature") or "").split("=", 1)[0].rstrip()
    return left.endswith("." + str(sym.get("name") or "\0"))


def _js_member_name(name: str, sym: dict, rules: frozenset) -> tuple[str, Optional[str]]:
    private = name.startswith("#")
    word = name[1:] if private else name
    if not _WORD_OR_DOLLAR.match(word):
        return "invalid", "not_an_identifier"
    if private and not str(sym.get("name") or "").startswith("#"):
        # `#name` is a different kind of member: every use outside the class breaks.
        return "invalid", "not_an_identifier"
    if word == "constructor" and (private or sym.get("parent")):
        return "invalid", "the_constructor"
    if not private and word in rules:
        # `x.delete()` is legal and `const { delete } = x` is not.
        return "not_checked", None
    return "valid", None
