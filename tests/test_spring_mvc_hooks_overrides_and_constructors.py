"""Spring calls these, so the delete check must not certify them (L-480).

On spring-petclinic, `check_delete_safe` graded nine symbols `safe_to_delete`
at 0.85 that the application needs: two `@InitBinder` methods and a
`@ModelAttribute` method (Spring MVC runs them before each handler), the
`@Override` of `WebMvcConfigurer.addInterceptors` (Spring calls it through
the library interface), and the constructors of four controllers and a
`@Component` formatter (Spring creates them and injects through the
constructor). None has a caller in the repository.

Now `@InitBinder` and `@ModelAttribute` join the JVM framework names; a JVM
`@Override` roots the method that carries it, never the class that holds it;
and a JVM constructor is graded on the class it builds.

The cases at the bottom keep today's answers: an unused private method in a
`@Controller` or `@Service` class, an unused public method of a plain class,
the constructor of a class nothing uses, and a class nothing uses that holds
an override.
"""

from __future__ import annotations

import pytest


def _rule():
    # Imported per call, so the end-to-end tests below still run (and fail)
    # against a tree that predates the new names.
    from jcodemunch_mcp.parser.context import _route_utils

    return _route_utils


_CONTROLLER = """package com.x;

@Controller
public class PetController {
    private final PetRepository pets;

    public PetController(PetRepository pets) {
        this.pets = pets;
    }

    @InitBinder("pet")
    public void initPetBinder(WebDataBinder dataBinder) {
        dataBinder.setDisallowedFields("id");
    }

    @ModelAttribute("types")
    public java.util.List<String> populatePetTypes() {
        return java.util.List.of();
    }

    @GetMapping("/pets/{id}")
    public String showPet(int id) {
        return pets.findById(id).toString();
    }

    private void unusedControllerHelper() {
        System.out.println("x");
    }
}
"""

_REPOSITORY = """package com.x;

public interface PetRepository {
    Object findById(int id);
}
"""

_CONFIG = """package com.x;

@Configuration
public class WebConfiguration implements WebMvcConfigurer {
    @Override
    public void addInterceptors(InterceptorRegistry registry) {
        registry.addInterceptor(null);
    }
}
"""

_FORMATTER = """package com.x;

@Component
public class PetTypeFormatter {
    private final PetRepository types;

    public PetTypeFormatter(PetRepository types) {
        this.types = types;
    }
}
"""

_SERVICE = """package com.x;

@Service
public class BillingService {
    private void unusedServiceHelper() {
        System.out.println("b");
    }
}
"""

# Live only because other code uses it: Receipt names Money as a type, and
# Money's one constructor is the only way to build one.
_MONEY = """package com.x;

public class Money {
    private final int cents;

    public Money(int cents) {
        this.cents = cents;
    }
}
"""

_RECEIPT = """package com.x;

@Service
public class Receipt {
    public String show(Money total) {
        return String.valueOf(total);
    }
}
"""

_UNUSED = """package com.x;

public class Leftover {
    public Leftover(int n) {
        System.out.println(n);
    }

    public void plainPublic() {
        System.out.println("p");
    }
}

public class Label {
    @Override
    public String toString() {
        return "label";
    }
}
"""

_FILES = {
    "PetController.java": _CONTROLLER,
    "PetRepository.java": _REPOSITORY,
    "WebConfiguration.java": _CONFIG,
    "PetTypeFormatter.java": _FORMATTER,
    "BillingService.java": _SERVICE,
    "Money.java": _MONEY,
    "Receipt.java": _RECEIPT,
    "Leftover.java": _UNUSED,
}


@pytest.fixture(scope="module")
def verdicts(tmp_path_factory):
    from jcodemunch_mcp.storage import IndexStore
    from jcodemunch_mcp.tools.check_delete_safe import check_delete_safe
    from jcodemunch_mcp.tools.index_folder import index_folder

    tmp = tmp_path_factory.mktemp("spring_mvc")
    root = tmp / "petshop"
    pkg = root / "src" / "main" / "java" / "com" / "x"
    pkg.mkdir(parents=True)
    (root / "pom.xml").write_text(
        "<project><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId></parent></project>\n",
        encoding="utf-8",
    )
    for fname, text in _FILES.items():
        (pkg / fname).write_text(text, encoding="utf-8")
    storage = str(tmp / "store")
    repo = index_folder(str(root), use_ai_summaries=False, storage_path=storage)["repo"]
    owner, name = repo.split("/", 1)
    index = IndexStore(base_path=storage).load_index(owner, name)
    # Keyed by the qualified part of the id: a constructor shares its class's name.
    out = {
        s["id"].split("::", 1)[1]: check_delete_safe(repo, s["id"], cross_repo=False, storage_path=storage)
        for s in index.symbols
        if s["kind"] in ("class", "method")
    }
    out["_repo"] = (repo, storage, index)
    return out


def _verdict(verdicts, key):
    assert key in verdicts, sorted(k for k in verdicts if not k.startswith("_"))
    return verdicts[key].get("verdict")


# -- the rule ---------------------------------------------------------------


@pytest.mark.parametrize("dec", ['@InitBinder("owner")', "@InitBinder", '@ModelAttribute("pet")', "@ModelAttribute"])
@pytest.mark.parametrize("language", ["java", "kotlin"])
def test_spring_mvc_controller_hooks_are_entry_points(dec, language):
    assert _rule().is_entry_point_decorator(dec, language), (dec, language)


@pytest.mark.parametrize("dec", ["@Override", "@java.lang.Override"])
def test_a_jvm_override_is_an_entry_point_and_is_named_as_one(dec):
    rule = _rule()
    assert rule.is_entry_point_decorator(dec, "java"), dec
    assert rule.is_jvm_override(dec, "java"), dec


@pytest.mark.parametrize("dec", ["@Overrides", "@OverrideMustInvoke", "@InitBinderX", "@ModelAttributes"])
def test_a_lookalike_is_not_an_entry_point(dec):
    assert not _rule().is_entry_point_decorator(dec, "java"), dec


@pytest.mark.parametrize("language", ["typescript", "python", None])
def test_override_and_the_mvc_hooks_root_nothing_outside_the_jvm(language):
    rule = _rule()
    for dec in ("@Override", "@InitBinder", "@ModelAttribute"):
        assert not rule.is_entry_point_decorator(dec, language), (dec, language)


# -- the nine petclinic shapes --------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "PetController.initPetBinder#method",
        "PetController.populatePetTypes#method",
        "WebConfiguration.addInterceptors#method",
        "PetController.PetController#method",
        "PetTypeFormatter.PetTypeFormatter#method",
    ],
)
def test_what_spring_calls_is_not_safe_to_delete(verdicts, key):
    assert _verdict(verdicts, key) == "entry_point", verdicts[key].get("signals")


def test_an_override_says_why_it_is_held(verdicts):
    out = verdicts["WebConfiguration.addInterceptors#method"]
    assert out["signals"]["entry_point"] == "override:@Override"
    assert "supertype" in out["recommended_action"]


def test_a_constructor_names_the_class_it_is_graded_on(verdicts):
    out = verdicts["PetController.PetController#method"]
    assert out["signals"]["entry_point"].startswith("constructor_of:PetController "), out["signals"]


def test_the_only_constructor_of_a_class_other_code_uses_is_not_safe_to_delete(verdicts):
    assert _verdict(verdicts, "Money.Money#method") != "safe_to_delete", verdicts["Money.Money#method"].get("signals")


def test_the_deletion_investigator_grades_a_constructor_on_its_class(verdicts):
    from jcodemunch_mcp.investigator import REFUTED, investigate_deletion_safety

    repo, storage, index = verdicts["_repo"]
    sid = next(s["id"] for s in index.symbols if s["id"].endswith("::PetTypeFormatter.PetTypeFormatter#method"))
    result = investigate_deletion_safety(repo, sid, storage_path=storage)
    entry = next(o for o in result["obligations"] if o["obligation"] == "not_entry_point")
    assert entry["status"] == REFUTED


# -- controls and today's answers -----------------------------------------


def test_the_get_mapping_control_stays_an_entry_point(verdicts):
    assert _verdict(verdicts, "PetController.showPet#method") == "entry_point"


def test_the_repository_control_stays_blocked_by_its_use(verdicts):
    assert _verdict(verdicts, "PetRepository.findById#method") not in ("safe_to_delete", "entry_point")


@pytest.mark.parametrize(
    "key",
    [
        "PetController.unusedControllerHelper#method",
        "BillingService.unusedServiceHelper#method",
        "Leftover.plainPublic#method",
        "Leftover.Leftover#method",
        "Label#class",
    ],
)
def test_what_nothing_uses_stays_safe_to_delete(verdicts, key):
    """An unused private method in a `@Controller` or `@Service` class, an
    unused public method, the constructor of a class nothing uses, and a
    class nothing uses that holds an override: an override roots its own
    method, never the class around it."""
    assert _verdict(verdicts, key) == "safe_to_delete", verdicts[key].get("signals")
