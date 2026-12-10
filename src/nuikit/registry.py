"""Families of items: one registry per family, config-first creation, discovery."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any, ClassVar, TypeVar, cast, get_args, get_origin

from attrs import define

from nuikit.config import Schema
from nuikit.configgen import ConfigFile
from nuikit.errors import ConfigError


class KindConfig(Schema):
    """Config whose `kind` names the registered item to build."""

    kind: str


@define
class Configurable[C: KindConfig]:
    """Item built from one validated config; its type argument is the config schema.

    `class Square(Shape[SquareConfig])` sets `Square.Config = SquareConfig`, which
    the factory validates raw data against. The registry stamps `kind`.
    """

    Config: ClassVar[type[KindConfig]] = KindConfig
    kind: ClassVar[str]

    config: C

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "Config" in cls.__dict__:
            return
        for base in cls.__dict__.get("__orig_bases__", ()):
            for arg in get_args(base):
                if isinstance(arg, type) and issubclass(arg, KindConfig):
                    cls.Config = arg


class BaseFactory[T]:
    """Registry of one family of items, keyed by `kind`.

    Declare `class XFactory(BaseFactory[Item])`, then decorate items with
    `@XFactory.register(kind)`. Items register on import, so the package that holds
    a family's kinds calls `import_submodules(__name__)`. `@register` must be the
    outermost decorator, above `@define`: attrs replaces the class, and the registry
    must hold the final one.
    """

    _registry: ClassVar[dict[str, type[Any]]]
    _base_type: ClassVar[type[Any]]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Own __orig_bases__ only: `class Sub(ConcreteFactory)` must share the parent's
        # registry, not silently start an empty one.
        for base in cls.__dict__.get("__orig_bases__", ()):
            for arg in get_args(base):
                origin = get_origin(arg) or arg
                if isinstance(origin, type):
                    cls._base_type = origin
                    cls._registry = {}
                    return
                if isinstance(arg, TypeVar):
                    return  # A generic intermediate, e.g. ConfigurableFactory[T].
        if not hasattr(cls, "_base_type"):
            name = cls.__name__
            raise TypeError(
                f"{name} must name its family: class {name}(BaseFactory[T])"
            )

    @classmethod
    def register[I: type](cls, kind: str) -> Callable[[I], I]:
        """Register the decorated attrs class under `kind` and stamp `kind` on it."""

        def decorator(item: I) -> I:
            name = f"{cls.__name__}: {item.__name__}"
            if "__attrs_attrs__" not in item.__dict__:
                raise TypeError(f"{name} needs @define or @frozen below @register")
            if not issubclass(item, cls._base_type):
                raise TypeError(f"{name} must subclass {cls._base_type.__name__}")
            if issubclass(item, Configurable) and not _names_config(item):
                example = f"{item.__name__}({cls._base_type.__name__}"
                raise TypeError(
                    f"{name} must name its config: "
                    f"class {example}[{item.__name__}Config])"
                )
            if kind in cls._registry:
                raise ValueError(f"{name}: kind '{kind}' is already registered")
            cast(Any, item).kind = kind
            cls._registry[kind] = item
            return item

        return decorator

    @classmethod
    def get_class(cls, kind: str) -> type[T]:
        """Return the class registered under `kind`."""
        if kind not in cls._registry:
            available = ", ".join(sorted(cls._registry)) or "none registered"
            family = cls._base_type.__name__.lower()
            raise ConfigError(
                f"unknown {family} kind '{kind}'; registered: {available}"
            )
        return cls._registry[kind]

    @classmethod
    def create(cls, kind: str, *args: Any, **kwargs: Any) -> T:
        """Build the item registered under `kind`."""
        return cls.get_class(kind)(*args, **kwargs)

    @classmethod
    def list_registered(cls) -> list[str]:
        """Return the registered kinds, sorted."""
        return sorted(cls._registry)


class ConfigurableFactory[T: Configurable[Any]](BaseFactory[T]):
    """Factory of Configurable items: pick the schema by `kind`, validate, build.

    Set `config_group` to generate `configs/<group>/<kind>.yaml` per kind: the file
    Hydra selects with `<group>=<kind>`. With `multiple`, several kinds are selected
    at once (`'<group>=[a,b]'`, quoted because zsh expands square brackets), each at
    its own key `<group>.<kind>`.
    """

    config_group: ClassVar[str | None] = None
    multiple: ClassVar[bool] = False

    @classmethod
    def validate(cls, data: Mapping[str, Any] | KindConfig) -> KindConfig:
        """Validate `data` against the Config of the item its `kind` selects."""
        if isinstance(data, KindConfig):
            schema = cls.get_class(data.kind).Config
            return data if isinstance(data, schema) else schema(**data.model_dump())
        # Callers pass what the annotation says; a YAML file can hold any value here.
        if not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            family = cls._base_type.__name__.lower()
            available = ", ".join(cls.list_registered())
            raise ConfigError(
                f"{family} config is {data!r}, not a mapping with a `kind`; "
                f"registered: {available}"
            )
        kind = data.get("kind")
        available = ", ".join(cls.list_registered())
        if not kind:
            raise ConfigError(f"config needs a `kind`; registered: {available}")
        if not isinstance(kind, str):
            family = cls._base_type.__name__.lower()
            raise ConfigError(
                f"{family} kind is {kind!r}, not a name; registered: {available}"
            )
        return cls.get_class(kind).Config.model_validate(data)

    @classmethod
    def from_config(cls, data: Mapping[str, Any] | KindConfig) -> T:
        """Build the item that `data["kind"]` names, from validated `data`."""
        config = cls.validate(data)
        return cls.get_class(config.kind)(config)


def import_submodules(package: str) -> None:
    """Import every module directly inside `package`, so their items register."""
    module = importlib.import_module(package)
    for info in pkgutil.iter_modules(module.__path__):
        importlib.import_module(f"{package}.{info.name}")


def import_tree(package: str) -> None:
    """Import `package` and every module below it except CLIs and `__main__` modules.

    Only folders with an `__init__.py` are read. `<package>.cli` is left alone, its
    `__init__` included.
    """
    _import_below(importlib.import_module(package), cli=f"{package}.cli")


def families(package: str) -> list[type[ConfigurableFactory[Any]]]:
    """Return the factories of `package` that declare a config_group.

    Imports the whole package first, so a family that nothing imports yet still
    gets its YAML generated and checked.
    """
    import_tree(package)
    found: list[type[ConfigurableFactory[Any]]] = []
    pending: list[type[ConfigurableFactory[Any]]] = [
        *ConfigurableFactory.__subclasses__()
    ]
    while pending:
        factory = pending.pop()
        pending += factory.__subclasses__()
        owned = "_registry" in factory.__dict__ and factory.config_group
        if owned and f"{factory.__module__}.".startswith(f"{package}."):
            found.append(factory)
    return sorted(found, key=lambda f: f.__qualname__)


def config_files(package: str) -> list[ConfigFile]:
    """Return `<group>/<kind>.yaml` for each kind of each `package` family."""
    return [
        ConfigFile(
            kind_path(factory, kind),
            factory.get_class(kind).Config,
            kind=kind,
            package=kind_package(factory, kind) if factory.multiple else None,
        )
        for factory in families(package)
        for kind in factory.list_registered()
    ]


def kind_path(factory: type[ConfigurableFactory[Any]], kind: str) -> str:
    """Return the generated YAML path of `kind`, relative to the configs directory."""
    return f"{factory.config_group}/{kind}.yaml"


def kind_package(factory: type[ConfigurableFactory[Any]], kind: str) -> str:
    """Return the config key a selected `kind` lands at: `<group>.<kind>`, dotted."""
    return f"{factory.config_group}/{kind}".replace("/", ".")


def _names_config(item: type[Configurable[Any]]) -> bool:
    """Tell whether `item`, or a class it extends below Configurable, set `Config`."""
    below = item.__mro__[: item.__mro__.index(Configurable)]
    return any("Config" in vars(base) for base in below)


def _import_below(parent: ModuleType, *, cli: str) -> None:
    # `pkgutil.walk_packages` imports a package before its caller can skip it.
    for info in pkgutil.iter_modules(
        getattr(parent, "__path__", []), f"{parent.__name__}."
    ):
        if info.name == cli or info.name.endswith(".__main__"):
            continue
        module = importlib.import_module(info.name)
        if info.ispkg:
            _import_below(module, cli=cli)
