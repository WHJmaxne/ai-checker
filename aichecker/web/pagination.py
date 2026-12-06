"""Shared API pagination helpers.

Pagination is opt-in at the HTTP boundary so existing callers that omit
``page``/``page_size`` retain their historical result limits and response
shape.  When either parameter is present, page sizes are bounded to keep a
single response predictable and requested pages are clamped to the final page.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any, Sequence, TypeVar

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

T = TypeVar("T")


@dataclass(frozen=True)
class Page:
    """Resolved page coordinates and response metadata."""

    page: int
    page_size: int
    total: int
    pages: int

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    def metadata(self) -> dict[str, int]:
        return {
            "total": self.total,
            "page": self.page,
            "page_size": self.page_size,
            "pages": self.pages,
        }


def requested(page: int | None, page_size: int | None) -> bool:
    """Return whether a request opted into the paginated response contract."""
    return page is not None or page_size is not None


def resolve(page: int | None, page_size: int | None, total: int) -> Page:
    """Resolve optional query values into a clamped :class:`Page`.

    FastAPI validates HTTP query values with ``Query(..., ge/le=...)``.  The
    explicit checks here keep the helper safe for direct callers and make the
    contract unambiguous for store/app tests.
    """
    if page is not None and (isinstance(page, bool) or page < 1):
        raise ValueError("page must be >= 1")
    if page_size is not None and (
        isinstance(page_size, bool) or page_size < 1 or page_size > MAX_PAGE_SIZE
    ):
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
    total = max(0, int(total))
    size = page_size or DEFAULT_PAGE_SIZE
    pages = max(1, ceil(total / size))
    requested_page = page or 1
    return Page(
        page=min(requested_page, pages),
        page_size=size,
        total=total,
        pages=pages,
    )


def slice_page(items: Sequence[T], page: Page) -> list[T]:
    """Slice an already-filtered in-memory collection for ``page``."""
    start = page.offset
    return list(items[start : start + page.page_size])


def with_metadata(payload: dict[str, Any], page: Page) -> dict[str, Any]:
    """Add the standard top-level pagination fields to a response."""
    payload.update(page.metadata())
    return payload


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "Page",
    "requested",
    "resolve",
    "slice_page",
    "with_metadata",
]
