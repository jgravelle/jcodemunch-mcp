"""Spring calls these itself, so the delete check must not certify them (L-465, L-468).

L-465. A Spring Boot project with no caller anywhere: `check_delete_safe`
graded a `@Scheduled` job, a `@KafkaListener`, an `@EventListener`, a
`@PostConstruct` hook, a `@Bean` factory and a `@Component` class
`safe_to_delete`, while a `@GetMapping` handler read `entry_point`. The
annotations were recorded (L-448); the shared entry-point rule knew only the
web mapping and controller annotations. The JVM framework names are a rule of
their own, read only for a JVM-language symbol, because the same capitalized
names mean something else elsewhere: Angular creates a `@Component` only when
something references it, so an unused one is dead.

L-468. A class with no annotation of its own that holds a `@GetMapping` method
read `safe_to_delete`, and deleting the class deletes the handler. The check
now reads the decorators of the symbols a class contains, under the shared
rule only: a data annotation whose ARGUMENT happens to be a word like `on` or
`app` must not root the class that holds it.
"""

from __future__ import annotations

import pytest


def is_entry_point_decorator(dec, language):
    # Imported per call, so the end-to-end tests below still run (and fail)
    # against a tree that predates the predicate.
    from jcodemunch_mcp.parser.context._route_utils import is_entry_point_decorator as rule

    return rule(dec, language)

CALLED_BY_SPRING = [
    "@Scheduled(fixedRate = 1000)",
    "@Scheduled(cron = \"0 0 * * * *\")",
    '@KafkaListener(topics = "orders")',
    '@RabbitListener(queues = "q")',
    '@JmsListener(destination = "d")',
    "@EventListener",
    "@EventListener(ApplicationReadyEvent.class)",
    "@PostConstruct",
    "@PreDestroy",
    "@Bean",
    '@Bean(name = "buffer")',
    "@ExceptionHandler(IllegalStateException.class)",
    "@Component",
    '@Service("users")',
    "@Repository",
    "@Configuration",
    "@ControllerAdvice",
    "@RestControllerAdvice",
    "@SpringBootApplication",
    "@org.springframework.context.annotation.Bean",
]

LOOKALIKES = [
    "@BeanParam",          # JAX-RS, a different annotation
    "@ComponentScan",      # configures scanning, calls nothing
    "@Scheduler",
    "@bean",
    "@service",
    "@Deprecated",
    # `@Override` left this list in L-480: an override is called through its
    # supertype, so it is rooted now (tests/test_spring_mvc_hooks_overrides_and_constructors.py).
]


@pytest.mark.parametrize("language", ["java", "kotlin"])
@pytest.mark.parametrize("dec", CALLED_BY_SPRING)
def test_a_spring_annotation_on_a_jvm_symbol_is_an_entry_point(dec, language):
    assert is_entry_point_decorator(dec, language), dec


@pytest.mark.parametrize("dec", LOOKALIKES)
def test_a_lookalike_on_a_jvm_symbol_is_not_an_entry_point(dec):
    assert not is_entry_point_decorator(dec, "java"), dec


@pytest.mark.parametrize("language", ["typescript", "python", None])
@pytest.mark.parametrize("dec", ["@Component({selector: 'x'})", "@Service()", "@Bean", "@Configuration"])
def test_the_same_names_outside_the_jvm_are_not_entry_points(dec, language):
    assert not is_entry_point_decorator(dec, language), (dec, language)


def test_the_shared_rule_still_holds_in_every_language():
    assert is_entry_point_decorator('@GetMapping("/x")', None)
    assert is_entry_point_decorator("@app.route('/')", "python")


_JOBS = """package com.x;

@Component
public class Jobs {
    @Scheduled(fixedRate = 1000)
    public void tick() { System.out.println("tick"); }

    @KafkaListener(topics = "orders")
    public void onOrder(String msg) { System.out.println(msg); }

    @RabbitListener(queues = "q")
    public void onRabbit(String msg) { System.out.println(msg); }

    @JmsListener(destination = "d")
    public void onJms(String msg) { System.out.println(msg); }

    @EventListener
    public void onStarted(Object event) { System.out.println(event); }

    @PostConstruct
    public void warmUp() { System.out.println("warm"); }

    @PreDestroy
    public void coolDown() { System.out.println("cool"); }

    public void neverCalled() { System.out.println("x"); }
}
"""

_CONFIG = """package com.x;

@Configuration
public class Config {
    @Bean
    public StringBuilder buffer() { return new StringBuilder(); }
}
"""

_STEREOTYPES = """package com.x;

@Service
class UserService { }

@Repository
class UserRepository { }

@SpringBootApplication
class DemoApplication { }

@RestControllerAdvice
class Errors {
    @ExceptionHandler(IllegalStateException.class)
    public String handle(IllegalStateException e) { return "x"; }
}

class Plain { }
"""

# L-468: classes with no annotation of their own.
_BARE = """package com.x;

public class Bare {
    @GetMapping("/bare")
    public String bare() { return "b"; }
}

public class Outer {
    public static class Inner {
        @Scheduled(fixedRate = 1000)
        public void tick2() { System.out.println("t"); }
    }
}

public class Runner {
    public void run() { System.out.println("r"); }
}

public class Order {
    @JsonProperty("on")
    public boolean getFlag() { return true; }
}

public class Settings {
    @Value("${app.name}")
    private String name;
}
"""

# Angular: a component nothing references is dead.
_UI = """import { Component } from '@angular/core';

@Component({selector: 'x-unused'})
export class UnusedWidget { }
"""


def _repo(tmp_path):
    from jcodemunch_mcp.tools.index_folder import index_folder

    root = tmp_path / "spring_app"
    pkg = root / "src" / "main" / "java" / "com" / "x"
    pkg.mkdir(parents=True)
    (root / "pom.xml").write_text(
        "<project><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId></parent></project>\n",
        encoding="utf-8",
    )
    for name, text in (("Jobs.java", _JOBS), ("Config.java", _CONFIG),
                       ("Stereotypes.java", _STEREOTYPES), ("Bare.java", _BARE)):
        (pkg / name).write_text(text, encoding="utf-8")
    web = root / "web"
    web.mkdir()
    (web / "ui.ts").write_text(_UI, encoding="utf-8")
    storage = str(tmp_path / "store")
    return index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"], storage


@pytest.fixture(scope="module")
def verdicts(tmp_path_factory):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe

    repo, storage = _repo(tmp_path_factory.mktemp("spring"))
    owner, name = repo.split("/", 1)
    index = IndexStore(base_path=storage).load_index(owner, name)
    out = {
        s["name"]: check_delete_safe(repo, s["id"], cross_repo=False, storage_path=storage)
        for s in index.symbols
        if s["kind"] in ("class", "method")
    }
    out["_repo"] = (repo, storage, index)
    return out


def test_spring_calls_these_so_none_is_safe_to_delete(verdicts):
    called_by_spring = [
        "tick", "onOrder", "onRabbit", "onJms", "onStarted", "warmUp", "coolDown",
        "buffer", "handle", "Jobs", "Config", "UserService", "UserRepository",
        "DemoApplication", "Errors",
    ]
    wrong = {n: verdicts[n].get("verdict") for n in called_by_spring if verdicts[n].get("verdict") != "entry_point"}
    assert wrong == {}, wrong


def test_an_unannotated_method_and_class_stay_deletable(verdicts):
    """Non-vacuity: the rule roots what Spring calls, not every symbol in a
    Spring project, and not every member of an annotated class."""
    for name in ("neverCalled", "Plain"):
        assert verdicts[name].get("verdict") == "safe_to_delete", (name, verdicts[name].get("signals"))


def test_an_unused_angular_component_stays_deletable(verdicts):
    out = verdicts["UnusedWidget"]
    assert out.get("verdict") == "safe_to_delete", out.get("signals")


def test_a_class_holding_a_route_handler_is_not_safe_to_delete(verdicts):
    out = verdicts["Bare"]
    assert out.get("verdict") == "entry_point", out.get("signals")
    assert out["signals"]["entry_point"] == 'member:bare decorator:@GetMapping("/bare")'


def test_a_class_holding_a_nested_class_with_a_job_is_not_safe_to_delete(verdicts):
    assert verdicts["Outer"].get("verdict") == "entry_point", verdicts["Outer"].get("signals")
    assert verdicts["Inner"].get("verdict") == "entry_point", verdicts["Inner"].get("signals")


@pytest.mark.parametrize("name", ["Runner", "Order", "Settings"])
def test_a_member_name_or_an_annotation_argument_does_not_root_its_class(verdicts, name):
    """Only a member's decorators under the shared rule count. A `run`
    method, `@JsonProperty("on")` and `@Value("${app.name}")` each match the
    delete check's own loose word list, and none of them roots its class."""
    out = verdicts[name]
    assert out.get("verdict") != "entry_point", (name, out.get("signals"))
    assert not out["signals"].get("entry_point"), (name, out.get("signals"))


def test_the_deletion_investigator_reads_the_members_too(verdicts):
    from jcodemunch_mcp.investigator import REFUTED, SATISFIED, investigate_deletion_safety

    repo, storage, index = verdicts["_repo"]

    def entry(name):
        sid = next(s["id"] for s in index.symbols if s["name"] == name and s["kind"] == "class")
        result = investigate_deletion_safety(repo, sid, storage_path=storage)
        return next(o for o in result["obligations"] if o["obligation"] == "not_entry_point")

    assert entry("Bare")["status"] == REFUTED
    assert entry("Plain")["status"] == SATISFIED
