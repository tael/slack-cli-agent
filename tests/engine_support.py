
from __future__ import annotations

from typing import Any


def named(engine_class: type[Any], name: str, **attrs: Any) -> Any:
    """Name and capabilities are Engine class variables. Real engines differ by class,
    so the double builds a class instead of overriding on the instance.
    """
    return type(f"{engine_class.__name__}_{name}", (engine_class,), {"name": name, **attrs})
