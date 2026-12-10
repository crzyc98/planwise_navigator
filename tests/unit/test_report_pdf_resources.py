"""PDF reports load only inline data and files beside a custom template (#1360)."""

from __future__ import annotations

from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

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
    refused: list[str] = []
    fetcher = report_render._restricted_url_fetcher(fake, None, refused)

    with pytest.raises(ValueError, match="refused"):
        fetcher.fetch("https://example.com/track.png")
    assert fetcher.fetch("data:text/plain,ok") == "response"

    assert fetcher.fetched == ["data:text/plain,ok"]
    assert refused == ["https://example.com/track.png"]
    assert fetcher.options["allowed_protocols"] == {"data", "file"}


def test_fetcher_for_weasyprint_before_68_is_a_function() -> None:
    fetched: list[str] = []
    fake = SimpleNamespace(default_url_fetcher=fetched.append)
    fetch = report_render._restricted_url_fetcher(fake, None, [])

    with pytest.raises(ValueError, match="refused"):
        fetch("file:///etc/passwd")
    fetch("data:text/plain,ok")

    assert fetched == ["data:text/plain,ok"]


class _FakeHTML:
    """Stands in for weasyprint.HTML: fetches every URL it is told about."""

    layout_urls: list[str] = []
    urls: list[str] = []

    def __init__(self, *, url_fetcher: _FakeURLFetcher, **_: object) -> None:
        self._fetcher = url_fetcher

    def _fetch(self, urls: list[str]) -> None:
        for url in urls:
            try:
                self._fetcher.fetch(url)
            except ValueError:
                continue  # WeasyPrint logs a failed fetch and carries on.

    def render(self) -> _FakeHTML:
        self._fetch(self.layout_urls)  # images, styles, fonts
        return self

    def write_pdf(self, target: str | None = None) -> bytes | None:
        self._fetch(self.urls)  # attachments are fetched while writing
        if target is None:
            return b"%PDF"
        Path(target).write_bytes(b"%PDF")
        return None


@pytest.fixture
def fake_weasyprint(monkeypatch: pytest.MonkeyPatch) -> type[_FakeHTML]:
    module = ModuleType("weasyprint")
    module.HTML = _FakeHTML  # type: ignore[attr-defined]
    module.URLFetcher = _FakeURLFetcher  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "weasyprint", module)
    monkeypatch.setattr(
        report_render, "_configure_macos_weasyprint_paths", lambda: None
    )
    return _FakeHTML


@pytest.mark.parametrize("urls_attr", ["layout_urls", "urls"])
def test_pdf_with_a_refused_link_fails_and_leaves_no_file(
    tmp_path: Path,
    fake_weasyprint: type[_FakeHTML],
    monkeypatch: pytest.MonkeyPatch,
    urls_attr: str,
) -> None:
    monkeypatch.setattr(fake_weasyprint, urls_attr, ["https://example.com/font.css"])
    output = tmp_path / "report.pdf"

    with pytest.raises(report_render.ReportTemplateError, match="example.com/font.css"):
        report_render._write_pdf("<html/>", output, tmp_path)

    assert not output.exists()


def test_pdf_with_only_allowed_links_is_written(
    tmp_path: Path, fake_weasyprint: type[_FakeHTML], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fake_weasyprint, "urls", ["data:text/plain,ok"])
    output = tmp_path / "report.pdf"

    report_render._write_pdf("<html/>", output, None)

    assert output.read_bytes() == b"%PDF"
