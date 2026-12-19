"""Spring AOP advice and JAX-RS resources are called by the framework (L-474).

Probe on v1 0a28ed03, a Java project with no caller anywhere: `check_delete_safe`
graded each `@Around`, `@Before`, `@After`, `@AfterReturning` and
`@AfterThrowing` advice method `safe_to_delete` at 1.0. It did the same for an
`@Aspect` class with no `@Component`, a JAX-RS resource class annotated
`@Path` that holds `@GET` and `@POST` handlers, and a `@HEAD` method.
`find_dead_code` listed every one of them, and every resource method, as dead
at 1.0. The annotations are recorded (L-448); the entry-point rule did not know
these names. This is L-465's mechanism one framework over.

`@GET`, `@POST` and `@DELETE` methods already read `entry_point`, but only
through the delete check's own loose word list (`get`, `post`, `delete`),
which the class member walk (L-468) and both dead-code tools do not read.

The names are added to the JVM framework rule, so they are case-sensitive and
read only for a JVM-language symbol. JUnit `@Test` is deliberately not added:
a pytest test function reads the same, and that is a v1 limitation.
"""

from __future__ import annotations

import pytest


def is_entry_point_decorator(dec, language):
    # Imported per call, so the end-to-end tests below still run (and fail)
    # against a tree that predates the change.
    from jcodemunch_mcp.parser.context._route_utils import is_entry_point_decorator as rule

    return rule(dec, language)


CALLED_BY_THE_FRAMEWORK = [
    "@Aspect",
    '@Around("execution(* com.x.service.*.*(..))")',
    '@Before("within(com.x..*)")',
    '@After("within(com.x..*)")',
    '@AfterReturning(pointcut = "within(com.x..*)", returning = "r")',
    '@AfterThrowing(pointcut = "within(com.x..*)", throwing = "e")',
    '@Pointcut("within(com.x..*)")',
    "@GET",
    "@POST",
    "@PUT",
    "@DELETE",
    "@HEAD",
    "@OPTIONS",
    "@PATCH",
    '@Path("/users")',
    "@org.aspectj.lang.annotation.Around(\"x()\")",
    "@jakarta.ws.rs.GET",
]

LOOKALIKES = [
    "@BeforeEach",       # JUnit 5 setup, a test runner concern (v1 limitation)
    "@AfterEach",
    "@BeforeAll",
    "@AfterAll",
    "@PathParam(\"id\")",  # a parameter annotation, calls nothing
    "@PathVariable",
    "@Getter",           # Lombok
    "@aspect",
    "@get",
    "@Test",
]


@pytest.mark.parametrize("language", ["java", "kotlin"])
@pytest.mark.parametrize("dec", CALLED_BY_THE_FRAMEWORK)
def test_an_aop_or_jaxrs_annotation_on_a_jvm_symbol_is_an_entry_point(dec, language):
    assert is_entry_point_decorator(dec, language), dec


@pytest.mark.parametrize("dec", LOOKALIKES)
def test_a_lookalike_on_a_jvm_symbol_is_not_an_entry_point(dec):
    assert not is_entry_point_decorator(dec, "java"), dec


@pytest.mark.parametrize("language", ["typescript", "python", None])
@pytest.mark.parametrize("dec", ["@Aspect", '@Around("x")', "@HEAD", '@Path("/x")', "@Pointcut"])
def test_the_same_names_outside_the_jvm_are_not_entry_points(dec, language):
    assert not is_entry_point_decorator(dec, language), (dec, language)


_ASPECTS = """package com.x.aop;

import org.aspectj.lang.ProceedingJoinPoint;
import org.aspectj.lang.annotation.*;

@Aspect
public class Timing {
    @Pointcut("within(com.x.service..*)")
    public void services() { }

    @Around("services()")
    public Object timeIt(ProceedingJoinPoint pjp) throws Throwable { return pjp.proceed(); }

    @Before("services()")
    public void logEntry() { System.out.println("in"); }

    @After("services()")
    public void logExit() { System.out.println("out"); }

    @AfterReturning(pointcut = "services()", returning = "r")
    public void logResult(Object r) { System.out.println(r); }

    @AfterThrowing(pointcut = "services()", throwing = "e")
    public void logError(Throwable e) { System.out.println(e); }
}
"""

_RESOURCE = """package com.x.api;

import javax.ws.rs.*;

@Path("/users")
public class UserResource {
    @GET
    @Path("/{id}")
    public String fetchUser(@PathParam("id") String id) { return id; }

    @POST
    public void createUser(String body) { System.out.println(body); }

    @PUT
    public void replaceUser(String body) { System.out.println(body); }

    @HEAD
    public void probeUsers() { }

    @OPTIONS
    public void describeUsers() { }

    @PATCH
    public void patchUser(String body) { System.out.println(body); }
}
"""

# L-468's shape: a class with no annotation of its own that holds handlers.
_HOLDERS = """package com.x.api;

public class Handlers {
    @HEAD
    public void probe() { }
}

public class AdviceHolder {
    @Around("execution(* *(..))")
    public Object around(Object pjp) { return pjp; }
}

public class Plain {
    public void neverCalled() { System.out.println("x"); }
}
"""


def _repo(tmp_path):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "jvm_app"
    aop = root / "src" / "main" / "java" / "com" / "x" / "aop"
    api = root / "src" / "main" / "java" / "com" / "x" / "api"
    aop.mkdir(parents=True)
    api.mkdir(parents=True)
    (aop / "Timing.java").write_text(_ASPECTS, encoding="utf-8")
    (api / "UserResource.java").write_text(_RESOURCE, encoding="utf-8")
    (api / "Holders.java").write_text(_HOLDERS, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


@pytest.fixture(scope="module")
def jvm_repo(tmp_path_factory):
    from jcodemunch_mcp.storage import IndexStore

    repo, storage = _repo(tmp_path_factory.mktemp("aop_jaxrs"))
    owner, name = repo.split("/", 1)
    index = IndexStore(base_path=storage).load_index(owner, name)
    return repo, storage, index


@pytest.fixture(scope="module")
def verdicts(jvm_repo):
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage, index = jvm_repo
    return {
        s["name"]: check_delete_safe(repo, s["id"], cross_repo=False, storage_path=storage)
        for s in index.symbols
        if s["kind"] in ("class", "method")
    }


FRAMEWORK_CALLED = [
    "Timing", "services", "timeIt", "logEntry", "logExit", "logResult", "logError",
    "UserResource", "fetchUser", "createUser", "replaceUser", "probeUsers",
    "describeUsers", "patchUser",
]


def test_the_framework_calls_these_so_none_is_safe_to_delete(verdicts):
    wrong = {n: verdicts[n].get("verdict") for n in FRAMEWORK_CALLED if verdicts[n].get("verdict") != "entry_point"}
    assert wrong == {}, wrong


def test_a_class_holding_advice_or_a_handler_is_not_safe_to_delete(verdicts):
    """The class member walk reads the shared rule only (L-468), so a name the
    delete check's loose word list alone knew (`@HEAD`) left its class
    deletable."""
    for name, member in (("Handlers", "probe"), ("AdviceHolder", "around")):
        out = verdicts[name]
        assert out.get("verdict") == "entry_point", (name, out.get("signals"))
        assert out["signals"]["entry_point"].startswith(f"member:{member} decorator:@"), out["signals"]


def test_an_unannotated_class_and_method_stay_deletable(verdicts):
    """Non-vacuity: the rule roots what the framework calls, not every symbol."""
    for name in ("Plain", "neverCalled"):
        assert verdicts[name].get("verdict") == "safe_to_delete", (name, verdicts[name].get("signals"))


def test_find_dead_code_does_not_list_them_at_the_default_floor(jvm_repo):
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    repo, storage, index = jvm_repo
    by_id = {s["id"]: s["name"] for s in index.symbols}
    out = find_dead_code(repo, storage_path=storage)
    listed = {by_id.get(d["symbol_id"]) for d in out.get("dead_symbols") or []}
    assert not (listed & set(FRAMEWORK_CALLED)), sorted(listed & set(FRAMEWORK_CALLED))
    # Non-vacuity: the same call still reports the unannotated method.
    assert "neverCalled" in listed, sorted(n for n in listed if n)


def test_find_dead_code_grades_them_as_framework_decorated(jvm_repo):
    from jcodemunch_mcp.tools.find_dead_code import find_dead_code

    repo, storage, index = jvm_repo
    by_id = {s["id"]: s["name"] for s in index.symbols}
    out = find_dead_code(repo, min_confidence=0.0, storage_path=storage)
    graded = {by_id.get(d["symbol_id"]): d for d in out.get("dead_symbols") or []}
    for name in FRAMEWORK_CALLED:
        if name in graded:
            assert graded[name]["reason"] == "framework_decorator", (name, graded[name])
            assert graded[name]["confidence"] <= 0.5, (name, graded[name])
