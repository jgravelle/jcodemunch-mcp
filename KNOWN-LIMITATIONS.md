# v1 limitations

When v1 misreads a construct, a call written inside it is still found, because the delete check searches the text of your files and not only the symbols. A symbol v1 missed gives you an empty search, which is not proof that it isn't there.

This page lists the parser gaps we know about and have decided not to fix in v1. Every entry is a **v1 limitation**. Each says what you will see and gives its ledger id (`L-nn`), so a report can name it.

## How these were chosen

We fix a parser gap in v1 when all three of these hold:

1. **Harm.** It can give a wrong answer from a safety check: a used symbol certified safe to delete, a wrong rename or blast-radius answer, lost data, or a broken install.
2. **Reach.** A user reported it, or it shows up in ordinary, popular code.
3. **Cost.** The fix is local to one part of the parser.

Every entry below fails at least one of the three. Most fail the first. A few can affect a safety or impact answer, and those say so.

## What these gaps can and cannot do

Most entries below make a symbol **missing**, **misnamed**, **filed under the wrong parent**, or **given the wrong kind**. You will notice that in search results, outlines and symbol lists.

**They do not hide a use that is written in your code.** `check_delete_safe` finds uses by scanning the text of every indexed file, and it leaves out only the target's own lines. A call made inside a symbol the parser missed or misfiled is still found. `get_dead_code_v2` also scans code that belongs to no symbol, which is where a missed symbol's body ends up. When the stored name is one no call could contain, as in the Nim entry L-05, the delete check says the name is not searchable and does not call the symbol safe.

We probed this on L-21 (C++), L-27 and L-31 (F#), and L-33 (Kotlin). In each, a function called only from inside the misparsed code still read as in use. For the other entries it follows from how the scan works, not from a probe. A gap that made a symbol's recorded span longer than its real text could hide a use. No entry below is known to do that.

**Two of these gaps do reach the delete check.** Some code has no written use, because a framework calls it. For that code the check relies on what marks it: an attribute such as `@RestController`, or the framework's own file layout. In two cases v1 cannot see that mark, and the check reads live code `safe_to_delete` at 1.0:

- **F# attributes are not recorded (L-466).** An ASP.NET controller written in F# with `[<ApiController>]`, `[<Route>]` and `[<HttpGet>]` reads safe to delete, type and member both.
- **A Next.js app with no `next.config` file is not recognized as Next.js (L-473).** A route handler such as `GET` in `app/api/users/route.ts` reads safe to delete.

Read the attributes yourself before you delete F# code, and check the route tree before you delete code in a Next.js app that has no `next.config` file.

**Tools that follow imports can undercount.** `get_blast_radius`, `find_importers` and `find_dead_code` read links between files. Where an entry says a link is missing, they can report no dependents for code that is in use, and `find_dead_code` can list it dead at 1.0. Run `check_delete_safe` before you delete.

What the rest can cost you is completeness. You cannot ask the delete check about a symbol that was never indexed, and a search for it comes back empty. Treat an empty search in one of the constructs below as "not indexed", not as "not there".

## By language

### C and C++

- **L-21.** A local variable constructed with arguments inside a function, `std::vector<int> v(n);`, is also indexed as a file-scope function `v`. You see an extra symbol.
- **L-23.** C and C++ treat a parenthesized declarator, `int (f)(int);`, differently: C++ indexes `f`, C indexes nothing.
- **L-24.** In `struct K { int x, f(int); };` the member `f` is not indexed.
- **L-25.** In a C++ list of prototypes, a later one whose parameter is a bare type name, `int f(int), h(Foo);`, is not indexed.
- **L-48.** Very large vendored headers can trip the C++ grammar's error recovery, and symbols after that point can carry a doubled namespace in their name (`testing.testing.X`).
- **L-49.** A C++ enum with a single enumerator behind an export macro publishes nothing.
- **L-50.** Two C enums declared with an export macro, one after the other, publish nothing.
- **L-51.** A class declared with an export macro inside a function body is misread.
- **L-53.** A C++ name declared past an omitted inline namespace is not qualified with it.
- **L-55.** A C header that uses `using` as a type name is read as C++ and loses the declaration after it.
- **L-56.** An explicit specialization of a C++ function template drops its template arguments from its name.
- **L-466.** C++ attributes such as `[[nodiscard]]` are not recorded as decorators, so a decorator search does not find them.

### F#

- **L-12.** A generic type is named with its type parameters and constraints, `IRepo<'T>`, so a search for `IRepo` alone may not find it.
- **L-13.** An explicit field, `val X : int`, is not indexed.
- **L-14.** An attributed member reports its attribute's line as its own.
- **L-17.** A binding whose pattern is a union-case constructor, `let Some x = f ()`, is indexed as a function `Some`.
- **L-18.** Signature files (`.fsi`) are parsed with the implementation grammar, so their `val` declarations may be missing.
- **L-27.** In a `type ... and ...` chain whose `and` lines are split by `#if`/`#else`, every type after the directive is missing.
- **L-28.** A tab-indented `let ... and ...` chain in a type body loses the later bindings. F# rejects tab indentation by default.
- **L-29.** `let [<Literal>] a = 1` binds nothing.
- **L-30.** `let x = 1;; type A = int` followed by a `#if`-split `and B = int` indexes `B` as a constant.
- **L-31.** A binding under `#if` inside a type body is missing.
- **L-466.** Attributes are not recorded as decorators, so a decorator search does not find them. Code that only a framework calls has no entry-point mark: an ASP.NET controller written in F# reads `safe_to_delete` at 1.0 from the delete check, and `find_dead_code` lists its file dead at 1.0, while it is live. A `[<EntryPoint>]` function reads as an entry point, but its file is still listed dead at 1.0.

### Kotlin

- **L-32.** Objects declared inside a property's accessors are not owned by the property.
- **L-33.** An own-line `by` delegate ends the class early: members after it are indexed at file scope instead of inside the class.
- **L-34.** A class on the same line as an annotation that takes arguments, `@Suppress("x") class K { ... }`, can be missing, with its functions indexed at file scope. `@Serializable class K` and an annotation on its own line are read correctly.
- **L-35.** What an `inline get()` body declares is not indexed.

### Nim

- **L-05.** A `var`, `let` or `const` section binding several names publishes one constant named after the whole list (`x*, y`). Neither name can be found on its own.
- **L-06.** A routine nested inside another routine is not indexed.

### Pascal

- **L-08.** A forward class declaration is indexed twice.
- **L-09.** A record's kind depends on how the grammar spells it.
- **L-10.** Overloads with different arities can confuse which one owns a body.

### Rust

- **L-370.** A `use` written inside a `/*! */` block doc comment is read as an import. This can only keep a file looking used.
- **L-371.** An item from a sibling crate used by its full path, with no `use`, does not link to a file. `get_blast_radius` can come back empty while the code is in use. If `Cargo.toml` sets a custom `[lib] path`, `find_dead_code` can also list that file dead at 1.0; a crate root at `src/lib.rs` is not listed. The delete check still finds the use and blocks.
- **L-372.** `use crate::m::*;` and `use crate::m;` in one file merge into a single import record. The file link is kept, but a `plan_refactoring` move can leave out the plain `use`, and the moved code then needs it added.
- **L-378.** `use m::{a, a as b};` records one name. The file link is kept.

### Scala

- **L-387.** sbt's `src/main/scala-3/` and `src/main/scala-2.13/` directories and Mill's `<module>/src/` layout are not read as source roots, so an import of code kept there can fail to link to its file. `get_blast_radius` and `find_dead_code` can then show that code as unused. The delete check still finds the use. Wildcard and same-package imports do link.
- **L-388.** No call references are recorded, so a caller list can be empty. The delete check still finds the use.
- **L-389.** A Scala 2 XML literal can hide an indented `import` after it.

### Other languages

- **L-03.** Enum members are not indexed in most languages.
- **L-04.** Fortran, Julia, Objective-C and SQL enums are not indexed.
- **L-473.** A Next.js app with no `next.config.*` file is not recognized as Next.js, even when `package.json` names `next`. Its route handlers have no entry-point mark: `GET` in `app/api/users/route.ts` reads `safe_to_delete` at 1.0 from the delete check, and `find_dead_code` lists the file dead at 1.0, while it is live. `create-next-app` writes a `next.config` file, so an app that still has it is not affected.
- **L-158.** PHP and Dart record no call references, so a caller list can be empty. The delete check still finds the use.
- **L-392.** Racket collection imports carry no marker that they were derived, so a `plan_refactoring` move can treat one as an import the file wrote.
- **L-453, L-471.** Swift, Groovy and Apex code that only the runtime calls (a Swift `@main` type or `@IBAction` handler, a Groovy `@RestController`, an Apex `@AuraEnabled` method) is read as an entry point by the delete check. A decorated file with no importer can still be listed dead at 1.0 by `find_dead_code`; the delete check still blocks the code the runtime calls.
- **L-464.** A few attribute positions are not recorded: PHP properties and constants, Dart fields, a GDScript annotation on the same line as `func`, and Scala constructors. A decorator search does not find them.
- **L-478.** Groovy: a Gradle `task copy(type: Copy) { }` is indexed as a function `copy`, so you see an extra symbol. A constructor, and the members of a class written on one line, are not indexed. The delete check still finds a call to a real `copy()` inside a task's body.

### Templates (Razor, Web Forms, EJS, Astro, dbt, Vue, Svelte)

- **L-118, L-127.** Some template and SQL macro files (EJS, Astro, Razor, dbt) are slow to read when a delimiter is never closed. The file is named in the index warnings if it runs past the per-file time limit.
- **L-182.** In ASP.NET Web Forms, a tag is split on a `<` or `>` inside a quoted attribute, so an event handler named later in that tag is not linked to the page. The delete check still finds the handler's name.
- **L-183.** In Web Forms, an unclosed `<%` inside a quoted attribute blanks the text up to the next `%>`, so handlers named there are not linked to the page.
- **L-124.** A Vue or Svelte docstring keeps the closing comment delimiter.

## Numbers and messages

These change a reported number or message, not which symbols exist.

- **L-394, L-401, L-403, L-404.** `param_count` can be off when a parameter list has a parenthesis inside a string default, a comma inside generic angle brackets, or a comma inside a comment (including PHP `#` comments).
- **L-413.** Some import forms count as a use in `get_untested_symbols`, so a function a test only imports can read as reached.
- **L-20.** When the grammar pack is missing, the warning undercounts the languages that are still read.
- **L-132.** Two SQL comment shapes give a less tidy docstring.
- **L-148.** One invalid escape in a scanned Python file can print a Python `SyntaxWarning`.

## Speed

- **L-119.** A Racket file nested 12,500 parentheses deep is not parsed. It is named in the index warnings.
- **L-476.** A Go `const ( ... )` block with thousands of names parses slowly, in time that grows with the square of the count. One of about 8,000 names can pass the parse budget, and the file is skipped. Its text is still searched, so no delete or dead-code answer goes wrong, but its own constants are missing from search and outlines. The skip is named in the index warnings, and `JCODEMUNCH_PARSE_BUDGET_SECONDS` raises the limit.
- **L-151.** A first index is slower than it was before 1.108.320. We recovered part of the difference and have not found the cause of the rest.
- **L-210.** Looking for `tsconfig.json` files does not skip virtual environments, which costs time on large trees.

## Behavior notes

- **L-120.** A bare Python module name resolves against the script's own directory first. Some layouts still create no link, such as a nested test importing a helper beside a `conftest.py` above it, so `find_importers` can come back empty.
- **L-201.** One import field carries two facts for different tools. When a JavaScript or TypeScript file imports one module both whole and by name, `find_importers` can miss links that run through a re-export.
- **L-333.** A signature's name lookup stops at the signature's last line. This holds for every parser today.
- **L-400.** `get_extraction_candidates` counts more Python call shapes than its documentation says, so it can count a file that never uses the function.
- **L-447.** After a framework is removed from a project, its entry-point rules apply until the next full index. This can only hide dead code, never report live code as dead.
- **L-475.** A test method has no caller in your code, because the test runner calls it. A JUnit `@Test` or `@BeforeEach` method and a pytest `test_` function read `safe_to_delete` at 0.85 when nothing else uses them. Deleting one breaks no build and no running code; it removes a test.
- **L-479.** When several processes open a brand-new index or cache file at the same moment, switching it to WAL mode can fail with "database is locked". Only performance telemetry rows can be lost; the first index save and the parse cache are not affected. A reader that opens a repository while its first index is still being written can also leave a marker that logs a false warning on each load, telling you to re-index for AST-based call graphs. Call graphs work as normal, and a full re-index removes the warning.

## Reporting a new one

If you hit a gap that is not listed here, open an issue with a small file that shows it. If it can make a safety check give a wrong answer, say so in the title. Those go first.
