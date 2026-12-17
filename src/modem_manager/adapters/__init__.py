"""Brand registry + factory (docs/02-adapters.md).

Slugs are the only brand names core ever sees. Adapter modules are
imported lazily so a missing/broken brand dependency never breaks the
registry itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .base import ModemAdapter

ADAPTER_META: dict[str, dict[str, object]] = {
    "huawei": {"label": "Huawei HiLink", "needs_username": True},
    "zte": {"label": "ZTE (skeleton, spike pending)", "needs_username": True},
}


def _load_huawei(**kwargs: object) -> "ModemAdapter":
    from .huawei import HuaweiAdapter

    return HuaweiAdapter(**kwargs)  # type: ignore[arg-type]


def _load_zte(**kwargs: object) -> "ModemAdapter":
    from .zte import ZteAdapter

    return ZteAdapter(**kwargs)  # type: ignore[arg-type]


_LOADERS: dict[str, Callable[..., "ModemAdapter"]] = {
    "huawei": _load_huawei,
    "zte": _load_zte,
}


def get_adapter(slug: str, instance_id: str, **kwargs: object) -> "ModemAdapter":
    """Create the adapter for one modem instance.

    Raises ValueError listing accepted slugs on typos (docs/02).
    """
    try:
        loader = _LOADERS[slug]
    except KeyError:
        accepted = ", ".join(sorted(_LOADERS))
        raise ValueError(
            f"unknown brand slug {slug!r}; accepted brands: {accepted}"
        ) from None
    return loader(instance_id=instance_id, **kwargs)
