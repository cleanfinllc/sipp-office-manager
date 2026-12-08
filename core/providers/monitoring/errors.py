"""Typed provider failures (design decision D2).

Drivers used to answer a 401, a 429 and a genuinely empty day identically —
``[]`` or ``None`` plus a printed WARNING — so callers could not tell "no data"
from "no access". Consequences measured in the review: a failed per-site alerts
fetch read as "alert cleared" (and ``ae_normal_at`` is write-once); an expired
Enphase refresh chain logged the same INFO line as an absent day; meter
true-up's own "every fetch failed" guard could not fire.

Drivers RAISE these; a multi-site fetch returns a :class:`SiteFetchResult` so a
partial failure is a value the caller must look at.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class ProviderError(Exception):
    """Base class for monitoring-provider failures."""


class ProviderAuthError(ProviderError):
    """The credential was refused (401/403, refresh chain dead). Not retryable
    without human action."""


class ProviderUnavailable(ProviderError):
    """The provider could not answer (5xx, 429, timeout, malformed body). Retryable."""


@dataclass
class SiteFetchResult(Generic[T]):
    """Result of asking several sites for something.

    ``ok_sites`` answered (possibly with nothing — a real empty answer);
    ``failed_sites`` could not be asked. A caller that reconciles "absent from
    the answer" must restrict itself to ``ok_sites``.
    """

    items: list[T] = field(default_factory=list)
    ok_sites: set[Any] = field(default_factory=set)
    failed_sites: dict[Any, str] = field(default_factory=dict)

    def record_ok(self, site: Any, items: list[T] | None = None) -> None:
        self.ok_sites.add(site)
        if items:
            self.items.extend(items)

    def record_failure(self, site: Any, exc: BaseException | str) -> None:
        self.failed_sites[site] = str(exc) if not isinstance(exc, str) else exc

    @property
    def complete(self) -> bool:
        return not self.failed_sites

    @property
    def all_failed(self) -> bool:
        return bool(self.failed_sites) and not self.ok_sites
