"""The plugin's skills name themselves, and their templates build what they promise."""

from __future__ import annotations

import ast
import importlib
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from omegaconf import OmegaConf

from nuikit import registry
from nuikit.config import Schema
from nuikit.errors import ConfigError

PLACEHOLDER = re.compile(r"<[^<>\n]+>")
NAME = re.compile(r"<\w+>")
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```$", flags=re.DOTALL | re.MULTILINE)
NAMES = {
    "<pkg>": "skillcheck",
    "<family>": "samplers",
    "<Family>": "Sampler",
    "<group>": "sampler",
    "<kind>": "constant",
    "<Kind>": "Constant",
    "<method>": "draw",
    "<Result>": "float",
    "<setting>": "value",
    "<type>": "float",
    "<default>": "1.0",
    "<body reading self.config>": "return self.config.value",
    "<behaviour_as_a_sentence>": "constant_sampler_always_draws_its_value",
    "<value>": "2.5",
    "<expected>": "2.5",
    "<cli>": "skillcheck",
    "<command>": "sample",
    "<Command>": "Sample",
}
SECOND_KIND = NAMES | {"<kind>": "steady", "<Kind>": "Steady"}
FAMILY = {
    "add-family/templates/base.py.tmpl": "<pkg>/<family>/base.py",
    "add-family/templates/family__init__.py.tmpl": "<pkg>/<family>/__init__.py",
    "add-family/templates/items__init__.py.tmpl": "<pkg>/<family>/items/__init__.py",
    "add-family-item/templates/item.py.tmpl": "<pkg>/<family>/items/<kind>.py",
}
FLAT = NAMES | {"<pkg>": "skillflat"}
# Where the skill tells a flat family's kind, and that kind's test, to import from.
FLAT_KIND = {"<pkg>.<family>.base": "<pkg>.<family>._base"}
FLAT_TEST = {"<pkg>.<family>.base": "<pkg>.<family>"}
FLAT_FAMILY = {
    "add-family/templates/base.py.tmpl": "<pkg>/<family>/_base.py",
    "add-family/templates/flat__init__.py.tmpl": "<pkg>/<family>/__init__.py",
    "add-family-item/templates/item.py.tmpl": "<pkg>/<family>/<kind>.py",
}
SKILLS = ["add-config-field", "add-family", "add-family-item", "entry-point"]


def render(text: str, names: Mapping[str, str] = NAMES) -> str:
    """Fill the template's names, then turn each prose placeholder into one word."""
    for placeholder, name in names.items():
        text = text.replace(placeholder, name)
    return PLACEHOLDER.sub("placeholder", text)


@pytest.fixture(scope="module")
def skills(pytestconfig: pytest.Config) -> Path:
    return pytestconfig.rootpath / "plugin" / "skills"


@pytest.fixture(scope="module")
def family(skills: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Render the family templates once, as the importable package `skillcheck`.

    The family has two kinds: the item template is filled a second time.
    """
    root = tmp_path_factory.mktemp("family")
    for names in (NAMES, SECOND_KIND):
        write_family(root, skills, FAMILY, names)
    sys.path.insert(0, str(root))
    yield root
    sys.path.remove(str(root))


@pytest.fixture(scope="module")
def flat(skills: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Render the flat layout of the same two kinds, as the package `skillflat`."""
    root = tmp_path_factory.mktemp("flat")
    for names in (FLAT, FLAT | {"<kind>": "steady", "<Kind>": "Steady"}):
        write_family(root, skills, FLAT_FAMILY, FLAT_KIND | names)
    sys.path.insert(0, str(root))
    yield root
    sys.path.remove(str(root))


def write_family(
    root: Path, skills: Path, layout: Mapping[str, str], names: Mapping[str, str]
) -> None:
    for template, target in layout.items():
        path = root / render(target, names)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = (skills / template).read_text(encoding="utf-8")
        path.write_text(render(text, names))


def flat_family_check(skills: Path, package: str = "skillflat") -> Callable[[], None]:
    """Return the invariant test the skill gives a project, filled for `package`."""
    text = (skills / "add-family" / "SKILL.md").read_text(encoding="utf-8")
    [test] = [block for block in PYTHON_BLOCK.findall(text) if "iter_modules" in block]
    source = render(test, NAMES | {"<pkg>": package})
    names: dict[str, Any] = {}
    exec(compile(source, "add-family/SKILL.md", "exec", dont_inherit=True), names)
    return names["test_every_public_module_of_a_flat_family_holds_the_kind_of_its_name"]


def kinds_after_import(root: Path, family: str, *, factory_in: str) -> str:
    """Return the kinds a new interpreter lists once it has imported only `family`."""
    code = (
        f"import {family}; from {factory_in} import SamplerFactory; "
        "print(SamplerFactory.list_registered())"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
    )
    return done.stdout + done.stderr


@pytest.mark.parametrize("skill", SKILLS)
def test_skill_names_itself_says_when_to_use_it_and_ships_its_templates(skills, skill):
    text = (skills / skill / "SKILL.md").read_text(encoding="utf-8")
    _, frontmatter, body = text.split("---\n", maxsplit=2)
    meta = OmegaConf.create(frontmatter)

    assert (meta.name, meta.description.startswith("Use when")) == (skill, True)
    # Claude Code shows `<` and `>` of a description as `&lt;` and `&gt;`.
    assert not set("<>") & set(meta.description)
    shipped = {p.name for p in (skills / skill).glob("templates/*.tmpl")}
    assert set(re.findall(r"templates/([\w.]+\.tmpl)", body)) == shipped


@pytest.mark.parametrize("skill", SKILLS)
def test_placeholder_table_explains_every_name_of_the_source_templates(skills, skill):
    body = (skills / skill / "SKILL.md").read_text(encoding="utf-8")
    table = [line for line in body.splitlines() if line.startswith("| `<")]
    sources = [
        path.read_text(encoding="utf-8")
        for path in (skills / skill).glob("templates/*.tmpl")
    ]

    assert set(NAME.findall("".join(sources))) <= set(NAME.findall("".join(table)))


def test_family_templates_build_a_family_that_registers_and_generates_configs(family):
    files = registry.config_files("skillcheck")
    base = importlib.import_module("skillcheck.samplers.base")

    sampler = base.SamplerFactory.from_config({"kind": "constant", "value": 2.0})

    assert ([(file.path, file.kind) for file in files], sampler.draw()) == (
        [("sampler/constant.yaml", "constant"), ("sampler/steady.yaml", "steady")],
        2,
    )


def test_flat_templates_build_a_family_that_registers_and_exports_its_factory(flat):
    files = registry.config_files("skillflat")
    samplers = importlib.import_module("skillflat.samplers")

    sampler = samplers.SamplerFactory.from_config({"kind": "steady", "value": 2.0})

    assert ([(file.path, file.kind) for file in files], sampler.draw()) == (
        [("sampler/constant.yaml", "constant"), ("sampler/steady.yaml", "steady")],
        2,
    )


def test_importing_the_family_registers_its_kinds(family):
    listed = kinds_after_import(
        family, "skillcheck.samplers", factory_in="skillcheck.samplers.base"
    )

    assert listed == "['constant', 'steady']\n"


def test_importing_the_flat_family_registers_its_kinds(flat):
    listed = kinds_after_import(
        flat, "skillflat.samplers", factory_in="skillflat.samplers"
    )

    assert listed == "['constant', 'steady']\n"


def test_item_test_template_passes_against_the_flat_family_from_its_package(
    skills, flat
):
    template = skills / "add-family-item" / "templates" / "test_item.py.tmpl"
    rendered = flat / "skillflat_test_constant.py"
    rendered.write_text(render(template.read_text(encoding="utf-8"), FLAT_TEST | FLAT))

    module = importlib.import_module("skillflat_test_constant")

    module.test_constant_sampler_always_draws_its_value()


def test_flat_family_check_of_the_skill_leaves_a_family_with_items_alone(
    skills, family
):
    flat_family_check(skills, "skillcheck")()


def test_flat_family_check_of_the_skill_names_a_family_with_a_misnamed_kind(
    skills, tmp_path, monkeypatch
):
    names = FLAT_KIND | NAMES | {"<pkg>": "skillodd"}
    layout = FLAT_FAMILY | {
        "add-family-item/templates/item.py.tmpl": "<pkg>/<family>/steady.py"
    }
    write_family(tmp_path, skills, layout, names)
    monkeypatch.syspath_prepend(str(tmp_path))

    with pytest.raises(AssertionError, match=r"skillodd\.samplers"):
        flat_family_check(skills, "skillodd")()


def test_flat_family_check_of_the_skill_passes_when_public_modules_are_the_kinds(
    skills, flat
):
    flat_family_check(skills)()


def test_flat_family_check_of_the_skill_names_a_family_with_a_public_helper(
    skills, flat
):
    helper = flat / "skillflat" / "samplers" / "helpers.py"
    helper.write_text("")

    try:
        with pytest.raises(AssertionError, match=r"skillflat\.samplers"):
            flat_family_check(skills)()
    finally:
        helper.unlink()  # The family is shared by this module's tests.


def test_multiple_family_field_of_the_skill_reports_every_bad_kind_by_its_path(
    skills, family
):
    text = (skills / "add-family" / "SKILL.md").read_text(encoding="utf-8")
    [field] = [block for block in PYTHON_BLOCK.findall(text) if "Annotated[" in block]
    names: dict[str, Any] = {"Schema": Schema}
    exec(
        compile(render(field), "add-family/SKILL.md", "exec", dont_inherit=True), names
    )
    selected = {
        kind: {"kind": kind, "value": "high"} for kind in ("constant", "steady")
    }

    with pytest.raises(ConfigError) as error:
        names["MainConfig"].from_hydra(OmegaConf.create({"sampler": selected}))

    lines = str(error.value).splitlines()
    assert [line.split(":")[0].strip() for line in lines[1:]] == [
        "sampler.constant.value",
        "sampler.steady.value",
    ]


def test_item_test_template_passes_against_the_rendered_family(skills, family):
    template = skills / "add-family-item" / "templates" / "test_item.py.tmpl"
    rendered = family / "skillcheck_test_constant.py"
    rendered.write_text(render(template.read_text(encoding="utf-8")))

    module = importlib.import_module("skillcheck_test_constant")

    module.test_constant_sampler_always_draws_its_value()


@pytest.mark.parametrize(
    ("template", "functions"),
    [
        ("command.py.tmpl", ["main"]),
        (
            "test_command.py.tmpl",
            ["test_sample_records_its_config_in_the_run_directory"],
        ),
    ],
    ids=["command", "test"],
)
def test_entry_point_template_is_python_with_docstring_and_future_import_once_filled(
    skills, template, functions
):
    path = skills / "entry-point" / "templates" / template

    tree = ast.parse(render(path.read_text(encoding="utf-8")))

    # A project's ruff asks for the docstring (D100) and, below 3.14, the import (I002).
    future = tree.body[1]
    assert (
        bool(ast.get_docstring(tree)),
        isinstance(future, ast.ImportFrom) and future.module,
        [n.name for n in tree.body if isinstance(n, ast.FunctionDef)],
    ) == (True, "__future__", functions)


def test_command_template_names_the_projects_checkout_for_run_json(skills):
    path = skills / "entry-point" / "templates" / "command.py.tmpl"

    tree = ast.parse(render(path.read_text(encoding="utf-8")))

    [call] = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "runs.start_run"
    ]
    assert {key.arg: ast.unparse(key.value) for key in call.keywords} == {
        "name": "cfg.run_name",
        "runs_dir": "paths.RUNS_DIR",
        "repo": "paths.ROOT",
    }
