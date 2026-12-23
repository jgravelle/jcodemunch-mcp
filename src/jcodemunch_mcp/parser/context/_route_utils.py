"""Shared utilities for route/middleware context providers.

This module provides common functionality used by multiple framework-specific
route providers: Flask, FastAPI, Express, Go routers, Django, Rails, etc.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from .base import FileContext

# Directories a source walk must never descend into. Dependency trees dwarf
# first-party source — a mid-sized node_modules is six figures of files — so the
# cost of touching them at all swamps the scan they precede.
DEFAULT_SKIP_DIRS = frozenset({
    "node_modules", "dist", "build", "vendor", "venv", ".venv", "target",
    ".next", ".nuxt", ".git", ".svn", ".hg", "__pycache__", ".tox",
    ".mypy_cache", ".pytest_cache", ".gradle", "bower_components",
})


def iter_source_files(
    root: Path,
    suffixes: frozenset[str] | set[str] | tuple[str, ...],
    skip_dirs: frozenset[str] | set[str] = DEFAULT_SKIP_DIRS,
) -> Iterator[tuple[Path, str]]:
    """Yield ``(absolute_path, repo_relative_posix_path)`` for matching files.

    Prunes ``skip_dirs`` AT THE WALK, which is the whole point: ``Path.glob``
    and ``rglob`` descend into every directory and can only be filtered after
    the fact, so a post-hoc ``if "node_modules" in path: continue`` still pays
    to enumerate the entire dependency tree — measured at ~3.3s per 9,600
    skipped files, repeated once per glob pattern. os.walk lets us drop the
    subtree before it is entered.

    Suffix matching is case-insensitive and each file is yielded once, however
    many patterns would have matched it.
    """
    wanted = {s.lower() for s in suffixes}
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for filename in filenames:
            if os.path.splitext(filename)[1].lower() not in wanted:
                continue
            abs_path = Path(dirpath) / filename
            rel = os.path.relpath(str(abs_path), root_str).replace(os.sep, "/")
            yield abs_path, rel

# Try to use tomllib for proper TOML parsing (Python 3.11+)
if sys.version_info >= (3, 11):
    import tomllib
else:
    tomllib = None  # type: ignore


# ---------------------------------------------------------------------------
# Expanded entry-point decorator regex (canonical, shared by all consumers)
# ---------------------------------------------------------------------------

ENTRY_POINT_DECORATOR_RE = re.compile(
    # Python: Flask/FastAPI/Sanic + Celery/task queues + pytest + Django DRF
    r"@(?:app|router|blueprint|api|bp|flask_app)\."
    r"(?:route|get|post|put|delete|patch|head|options|websocket|before_request|after_request)"
    r"|@pytest\.fixture"
    r"|@(?:cli|app)\.command"
    r"|@(?:celery|huey|dramatiq|rq)\."
    r"|@task\b"
    r"|@event_handler\b"
    r"|@on_event\b"
    # Java: Spring Boot annotations
    r"|@(?:Get|Post|Put|Delete|Patch|Request)Mapping\b"
    r"|@(?:Rest)?Controller\b"
    # TypeScript: NestJS decorators
    r"|@(?:Get|Post|Put|Patch|Delete|Head|Options|All)\s*\("
    r"|@Controller\s*\("
    # C#: ASP.NET attributes
    r"|\[Http(?:Get|Post|Put|Patch|Delete|Head|Options)(?:\s*\(?|$)"
    r"|\[Route\s*(?:\(|$)",
    re.IGNORECASE,
)

# What a JVM framework calls itself, with no caller in the code (L-465):
# Spring's `@Scheduled` jobs, message and event listeners, lifecycle hooks,
# bean factories, exception handlers, and the classes it instantiates
# (stereotypes, configuration, controller advice, the Boot application).
# ⚠ Read ONLY for JVM-language symbols: the same capitalized names mean
# something else elsewhere (Angular creates a `@Component` only when a module,
# route or template references it, so an unused one is dead). Case-sensitive,
# and `\b` keeps `@BeanParam` and `@ComponentScan` out. An optional package
# qualifier covers `@org.springframework...Bean`.
# (L-474) Also the AspectJ / Spring AOP names (the aspect, its pointcuts and
# its advice, which the weaver calls) and the JAX-RS resource names (the
# resource and its HTTP-method handlers, which the runtime calls). `\b` keeps
# JUnit's `@BeforeEach`/`@AfterEach` and JAX-RS's `@PathParam` out.
# (L-480) Also Spring MVC's per-request controller hooks, `@InitBinder` and
# `@ModelAttribute`, which the dispatcher calls before a handler runs.
JVM_FRAMEWORK_DECORATOR_RE = re.compile(
    r"@(?:[A-Za-z_]\w*\.)*"
    r"(?:Scheduled|KafkaListener|RabbitListener|JmsListener|EventListener"
    r"|PostConstruct|PreDestroy|Bean|ExceptionHandler|InitBinder|ModelAttribute"
    r"|Component|Service|Repository|Configuration"
    r"|ControllerAdvice|RestControllerAdvice|SpringBootApplication"
    r"|Aspect|Pointcut|Around|Before|After|AfterReturning|AfterThrowing"
    r"|GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH|Path)\b"
)

# (L-480) An override is called through its supertype, which is often a
# library type (`WebMvcConfigurer.addInterceptors`, `Formatter.parse`), so no
# caller of it appears in the repository. It is never deletable by absence.
# Read only for JVM-language symbols; `\b` keeps `@OverrideMustInvoke` out.
JVM_OVERRIDE_DECORATOR_RE = re.compile(r"@(?:java\.lang\.)?Override\b")

_JVM_LANGUAGES = frozenset({"java", "kotlin", "scala", "groovy"})

# (L-453, L-471) What the Apple and Salesforce runtimes call with no caller in
# the repository. Swift: the app's `@main` type, and the methods and outlets a
# storyboard or nib binds (`@IBAction`, `@IBOutlet`) or a selector reaches
# (`@objc`). Exact spelling, as Swift is case-sensitive; `@objcMembers` and
# `@IBDesignable` are not entry points. Apex: Lightning (`@AuraEnabled`),
# Visualforce (`@RemoteAction`), Flow (`@InvocableMethod`/`@InvocableVariable`)
# and the REST service annotations. Apex names are case-insensitive.
SWIFT_RUNTIME_DECORATOR_RE = re.compile(r"@(?:main|IBAction|IBOutlet|IBSegueAction|objc)(?![\w$])")
APEX_RUNTIME_DECORATOR_RE = re.compile(
    r"@(?:AuraEnabled|RemoteAction|InvocableMethod|InvocableVariable|RestResource"
    r"|Http(?:Get|Post|Put|Patch|Delete))\b",
    re.IGNORECASE,
)


def is_entry_point_decorator(decorator, language=None) -> bool:
    """THE entry-point decorator rule every reader asks (L-465).

    The shared pattern for every language, plus the JVM framework names for a
    JVM-language symbol and the runtime attributes of Swift and Apex. `language` is the symbol's own `language` field; an
    unknown language gets the shared pattern only.
    """
    text = str(decorator)
    if ENTRY_POINT_DECORATOR_RE.search(text):
        return True
    if language in _JVM_LANGUAGES:
        return bool(
            JVM_FRAMEWORK_DECORATOR_RE.search(text) or JVM_OVERRIDE_DECORATOR_RE.search(text)
        )
    if language == "swift":
        return bool(SWIFT_RUNTIME_DECORATOR_RE.match(text.lstrip()))
    if language == "apex":
        return bool(APEX_RUNTIME_DECORATOR_RE.match(text.lstrip()))
    return False


def is_jvm_override(decorator, language=None) -> bool:
    """Whether `decorator` is a JVM `@Override` (L-480).

    It roots the method that carries it, never the class that holds it: an
    unused class with a `toString` override is still dead, so the delete
    check's member walk asks this to skip it.
    """
    return language in _JVM_LANGUAGES and bool(JVM_OVERRIDE_DECORATOR_RE.search(str(decorator)))


# ---------------------------------------------------------------------------
# Dependency detection
# ---------------------------------------------------------------------------

_MANIFEST_PARSERS: dict[str, callable] = {}


def _parse_requirements_txt(content: str) -> set[str]:
    """Extract package names from a requirements.txt file."""
    packages: set[str] = set()
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        # Handle options like -r, -e, --index-url, etc.
        if line.startswith("-"):
            continue
        # Handle versions: package==1.0.0, package>=1.0.0, package~=1.0.0
        pkg = re.split(r"[<>=!~]", line)[0].strip()
        if pkg:
            packages.add(pkg)
    return packages


def _parse_pyproject_toml_deps(content: str) -> set[str]:
    """Extract package names from pyproject.toml [project.dependencies] or [project.optional-dependencies]."""
    packages: set[str] = set()

    # Try to use tomllib for proper TOML parsing
    if tomllib is not None:
        try:
            data = tomllib.loads(content)
            project = data.get("project", {})
            for dep_list in [project.get("dependencies", []), project.get("optional-dependencies", {})]:
                if isinstance(dep_list, list):
                    for dep in dep_list:
                        if isinstance(dep, str):
                            pkg = re.split(r"[<>=!~]", dep)[0].strip()
                            if pkg:
                                packages.add(pkg)
                        elif isinstance(dep, dict):
                            # Inline table format: {package = "version"}
                            for pkg in dep.keys():
                                packages.add(pkg)
                elif isinstance(dep_list, dict):
                    # Optional deps dict: {dev: ["pkg1", "pkg2"]}
                    for dep in dep_list.values():
                        if isinstance(dep, list):
                            for d in dep:
                                if isinstance(d, str):
                                    pkg = re.split(r"[<>=!~]", d)[0].strip()
                                    if pkg:
                                        packages.add(pkg)
            return packages
        except Exception:
            pass

    # Fallback: regex-based extraction for Python < 3.11 (no tomllib)
    # Pattern handles ] inside quoted strings like "flask[async]"
    _TOML_ARRAY = r'(?:[^"\]]*"[^"]*")*[^"\]]*'
    # 1) Match dependencies = ["pkg1", "pkg2>=1.0", "pkg3[extra]"]
    for m in re.finditer(r'dependencies\s*=\s*\[(' + _TOML_ARRAY + r')\]', content, re.DOTALL):
        for dep_m in re.finditer(r'"([^"]+)"', m.group(1)):
            pkg = re.split(r'[\[<>=!~;]', dep_m.group(1))[0].strip()
            if pkg:
                packages.add(pkg)
    # 2) Match optional-dependencies groups: dev = ["pytest", "flask[async]"]
    opt_section = re.search(
        r'\[project\.optional-dependencies\]\s*\n(.*?)(?:\n\[|\Z)',
        content, re.DOTALL,
    )
    if opt_section:
        for m in re.finditer(r'\w+\s*=\s*\[(' + _TOML_ARRAY + r')\]', opt_section.group(1), re.DOTALL):
            for dep_m in re.finditer(r'"([^"]+)"', m.group(1)):
                pkg = re.split(r'[\[<>=!~;]', dep_m.group(1))[0].strip()
                if pkg:
                    packages.add(pkg)
    return packages


def _parse_package_json_deps(content: dict) -> set[str]:
    """Extract package names from package.json dependencies/devDependencies."""
    packages: set[str] = set()
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        if key in content:
            packages.update(content[key].keys())
    return packages


def _parse_build_gradle(content: str) -> set[str]:
    """Extract dependency strings from build.gradle."""
    packages: set[str] = set()
    for line in content.splitlines():
        line = line.strip()
        # Match implementation 'group:artifact:version' or compile 'group:artifact'
        m = re.search(r"['\"]([^'\"]+)['\"]", line)
        if m:
            packages.add(m.group(1))
    return packages


def _parse_go_mod(content: str) -> set[str]:
    """Extract module paths from go.mod require block."""
    packages: set[str] = set()
    in_require = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("require ("):
            in_require = True
            continue
        if in_require and stripped == ")":
            in_require = False
            continue
        if in_require:
            # Each line should be a module path with optional version
            parts = stripped.split()
            if parts:
                pkg = parts[0].strip()
                if pkg and not pkg.startswith("//"):
                    packages.add(pkg)
    return packages


def _parse_gemfile(content: str) -> set[str]:
    """Extract gem names from Gemfile."""
    packages: set[str] = set()
    for line in content.splitlines():
        line = line.strip()
        m = re.match(r"gem\s+['\"]([^'\"]+)['\"]", line)
        if m:
            packages.add(m.group(1))
    return packages


def _parse_mix_exs(content: str) -> set[str]:
    """Extract dependency names from mix.exs."""
    packages: set[str] = set()
    in_deps = False
    for line in content.splitlines():
        stripped = line.strip()
        if "def deps do" in stripped:
            in_deps = True
            continue
        if in_deps and stripped.startswith("end"):
            in_deps = False
            continue
        if in_deps and ":" in stripped:
            # Match {:phoenix, "~> 1.7.0"}
            m = re.search(r":(\w+)", stripped)
            if m:
                packages.add(m.group(1))
    return packages


_MANIFEST_PARSERS = {
    "requirements.txt": _parse_requirements_txt,
    "pyproject.toml": _parse_pyproject_toml_deps,
    "package.json": lambda content: _parse_package_json_deps(json.loads(content) if isinstance(content, str) else content),
    "build.gradle": _parse_build_gradle,
    "go.mod": _parse_go_mod,
    "Gemfile": _parse_gemfile,
    "mix.exs": _parse_mix_exs,
}


def has_dependency(folder: Path, name: str, manifests: list[str]) -> bool:
    """Check if dependency exists in any manifest file.

    Args:
        folder: Project root path.
        name: Dependency name to search for (substring match).
        manifests: List of manifest filenames to check.

    Returns:
        True if the dependency is found in any manifest.
    """
    name_lower = name.lower()
    for manifest in manifests:
        manifest_path = folder / manifest
        if not manifest_path.exists():
            continue
        try:
            content = manifest_path.read_text("utf-8", errors="replace")
        except Exception:
            continue

        parser = _MANIFEST_PARSERS.get(manifest)
        if parser is None:
            continue

        try:
            packages = parser(content)
        except Exception:
            continue

        for pkg in packages:
            if name_lower in pkg.lower():
                return True
    return False


def read_package_json(folder: Path) -> dict:
    """Safe package.json reader returning {} on failure."""
    pkg_path = folder / "package.json"
    if not pkg_path.exists():
        return {}
    try:
        return json.loads(pkg_path.read_text("utf-8", errors="replace"))
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# FileContext factory for routes
# ---------------------------------------------------------------------------

def make_route_file_context(
    framework: str,
    routes: list[dict],
    kind: str = "route",
) -> FileContext:
    """Build a standardized FileContext for route files.

    Args:
        framework: Framework name (e.g., "fastapi", "flask", "express").
        routes: List of route dicts, each with at least "verb" and "path".
        kind: Kind of context ("route" or "middleware").

    Returns:
        FileContext with standardized tags and properties.
    """
    tags = [f"{framework}-{kind}", "endpoint", "http"]

    if not routes:
        return FileContext(
            description="",
            tags=tags,
            properties={"framework": framework},
        )

    # Build description from routes
    route_summaries = []
    http_methods: set[str] = set()
    for route in routes:
        verb = route.get("verb", "GET").upper()
        path = route.get("path", "/")
        http_methods.add(verb)
        route_summaries.append(f"{verb} {path}")

    # Truncate if too many routes
    if len(route_summaries) > 20:
        description = f"{framework.capitalize()} {kind}: {', '.join(route_summaries[:20])} ... (+{len(route_summaries) - 20} more)"
    else:
        description = f"{framework.capitalize()} {kind}: {', '.join(route_summaries)}"

    return FileContext(
        description=description,
        tags=tags,
        properties={
            "routes": "; ".join(route_summaries),
            "http_methods": ", ".join(sorted(http_methods)),
            "framework": framework,
        },
    )
