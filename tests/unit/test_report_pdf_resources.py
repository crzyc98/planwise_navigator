"""PDF reports load only inline data and files beside a custom template (#1360)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from planalign_api.services import report_render

pytestmark = [pytest.mark.fast]


def test_inline_data_is_allowed_without_a_template() -> None:
    assert report_render.is_allowed_report_resource("data:image/png;base64,AA==", None)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/logo.png",
        "https://example.com/style.css",
        "ftp://example.com/x",
        "file:///etc/passwd",
        "file://fileserver/share/logo.png",
    ],
)
def test_network_and_outside_files_are_refused(tmp_path: Path, url: str) -> None:
    assert not report_render.is_allowed_report_resource(url, None)
    assert not report_render.is_allowed_report_resource(url, tmp_path)


def test_files_beside_the_template_are_allowed(tmp_path: Path) -> None:
    template_dir = tmp_path / "my template"
    template_dir.mkdir()
    inside = (template_dir / "logo.png").as_uri()
    escaping = template_dir.as_uri() + "/../secret.txt"
    sibling = (tmp_path / "my template2" / "logo.png").as_uri()

    assert report_render.is_allowed_report_resource(inside, template_dir)
    assert not report_render.is_allowed_report_resource(escaping, template_dir)
    assert not report_render.is_allowed_report_resource(sibling, template_dir)


class _FakeURLFetcher:
    def __init__(self, **options: object) -> None:
        self.options = options
        self.fetched: list[str] = []

    def fetch(self, url: str, headers: object = None) -> str:
        self.fetched.append(url)
        return "response"


def test_fetcher_refuses_before_weasyprint_fetches() -> None:
    fake = SimpleNamespace(URLFetcher=_FakeURLFetcher)
    fetcher = report_render._restricted_url_fetcher(fake, None)

    with pytest.raises(ValueError, match="own folder"):
        fetcher.fetch("https://example.com/track.png")
    assert fetcher.fetch("data:text/plain,ok") == "response"

    assert fetcher.fetched == ["data:text/plain,ok"]
    assert fetcher.options["allowed_protocols"] == {"data", "file"}


def test_fetcher_for_weasyprint_before_68_is_a_function() -> None:
    fetched: list[str] = []
    fake = SimpleNamespace(default_url_fetcher=fetched.append)
    fetch = report_render._restricted_url_fetcher(fake, None)

    with pytest.raises(ValueError, match="own folder"):
        fetch("file:///etc/passwd")
    fetch("data:text/plain,ok")

    assert fetched == ["data:text/plain,ok"]
