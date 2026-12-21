"""The trafilatura names a page's title and date are read through, pinned.

:func:`threetears.search.page_read._page_facts` calls ``trafilatura.metadata``'s ``examine_meta``,
``extract_meta_json``, ``extract_title`` and ``extract_url``, the ``Document`` they hand back's ``clean_and_trim``,
and ``trafilatura.settings.set_date_params``: the steps ``extract_metadata`` takes, none in the module's ``__all__``.
The extract extra bounds trafilatura below its next major (``packages/search/pyproject.toml``); a relock within it that
renames, drops or reshapes one fails here, by name, never on a reader's page.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, cast

import pytest
import trafilatura
import trafilatura.metadata
import trafilatura.settings

_PAGE = (
    "<html><head><title>Capybara habitats</title>"
    '<link rel="canonical" href="https://example.org/capybaras"></head>'
    "<body><article><p>Capybaras range across most of South America.</p></article></body></html>"
)


def _named(owner: Any, name: str) -> Callable[..., Any]:
    found = getattr(owner, name, None)
    where = getattr(owner, "__name__", type(owner).__qualname__)
    assert callable(found), f"{where}.{name} is gone or no longer callable: page_read._page_facts calls it"
    return cast("Callable[..., Any]", found)


@pytest.mark.parametrize(
    ("module", "name", "args", "kwargs"),
    [
        (trafilatura.metadata, "examine_meta", ("tree",), {}),
        (trafilatura.metadata, "extract_meta_json", ("tree", "found"), {}),
        (trafilatura.metadata, "extract_title", ("tree",), {}),
        (trafilatura.metadata, "extract_url", ("tree", "url"), {}),
        (trafilatura.settings, "set_date_params", (), {"extensive": False}),
    ],
)
def test_each_name_page_read_calls_takes_the_arguments_it_is_called_with(
    module: Any, name: str, args: tuple[str, ...], kwargs: dict[str, Any]
) -> None:
    """Flips if a trafilatura release drops one of the names or changes its signature so the call
    ``page_read._page_facts`` makes no longer binds."""
    inspect.signature(_named(module, name)).bind(*args, **kwargs)


def test_the_document_they_hand_back_holds_a_title_and_url_and_cleans_itself() -> None:
    """Flips if the ``Document`` the metadata steps hand back loses the ``title`` or ``url`` page_read reads and sets,
    or its ``clean_and_trim`` (called with no arguments)."""
    tree = trafilatura.load_html(_PAGE)
    found = trafilatura.metadata.examine_meta(tree)
    found = trafilatura.metadata.extract_meta_json(tree, found)
    assert hasattr(found, "title") and hasattr(found, "url")
    inspect.signature(_named(found, "clean_and_trim")).bind()
    found.title = found.title or trafilatura.metadata.extract_title(tree)
    found.url = found.url or trafilatura.metadata.extract_url(tree, "https://example.org/x")
    found.clean_and_trim()
    assert found.title == "Capybara habitats"
    assert found.url == "https://example.org/capybaras"
