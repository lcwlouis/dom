"""Import aiogram's Telegram types without building all of their validators.

aiogram asks pydantic to build each type's validator on first use (`defer_build`), then builds every one of its 400 or so
anyway at the end of `aiogram/types/__init__.py`: about 170 MB of memory and a second of a fast machine's CPU, for types
Dom mostly never meets. Importing this module first skips that loop, and each type is built when it is first used.

The loop's other job is to hand over the names the types refer to each other by. That is kept: `model_rebuild`, which
pydantic calls on first use, gets the same names. If aiogram is already imported, or a version of it no longer does this,
nothing here changes anything.
"""

import sys
from typing import Any

from pydantic import BaseModel


def _install() -> None:
    if "aiogram.types" in sys.modules:
        return
    build = BaseModel.__dict__["model_rebuild"]
    names: dict[str, Any] = {}

    def remember(cls, *, _types_namespace=None, **options):
        if _types_namespace is None or not cls.__module__.startswith("aiogram.types."):
            return build.__func__(cls, _types_namespace=_types_namespace, **options)
        names.update(_types_namespace)
        return None

    BaseModel.model_rebuild = classmethod(remember)
    try:
        import aiogram.types  # noqa: F401
    finally:
        BaseModel.model_rebuild = build
    if not names:
        return

    # A type that holds another builds it too, looking names up in that one's own module, which has most of them only for
    # type checkers.
    for module_name, module in list(sys.modules.items()):
        if module_name.startswith("aiogram.types."):
            for name, value in names.items():
                vars(module).setdefault(name, value)

    from aiogram.types.base import TelegramObject

    def build_named(cls, *, _types_namespace=None, **options):
        return build.__func__(cls, _types_namespace=names if _types_namespace is None else _types_namespace, **options)

    TelegramObject.model_rebuild = classmethod(build_named)


_install()
