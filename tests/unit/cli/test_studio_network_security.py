"""Regression tests for PlanAlign Studio's network-security defaults."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from planalign_cli.commands import studio

pytestmark = pytest.mark.fast


def test_bind_host_defaults_to_loopback(monkeypatch) -> None:
    monkeypatch.delenv("PLANALIGN_API_HOST", raising=False)

    assert studio._resolve_bind_host(None) == "127.0.0.1"


def test_bind_host_uses_environment_and_explicit_override(monkeypatch) -> None:
    monkeypatch.setenv("PLANALIGN_API_HOST", "192.0.2.10")

    assert studio._resolve_bind_host(None) == "192.0.2.10"
    assert studio._resolve_bind_host("localhost") == "localhost"


def _settings(tmp_path: Path, env_lines: tuple[str, ...] = ()):
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(env_lines) + "\n")
    return studio._load_api_settings("127.0.0.1", env_file)


def test_non_loopback_without_token_prints_security_warning(
    monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)

    studio._warn_for_unsafe_bind("0.0.0.0", _settings(tmp_path))

    assert "SECURITY WARNING" in capsys.readouterr().out


def test_loopback_and_authenticated_bindings_do_not_warn(
    monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    studio._warn_for_unsafe_bind("127.0.0.1", _settings(tmp_path))
    # A token set only in .env counts, as it does for the API.
    with_token = _settings(tmp_path, ("PLANALIGN_API_TOKEN=test-studio-api-token",))
    studio._warn_for_unsafe_bind("0.0.0.0", with_token)

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("bad_token", ["", "   ", "too-short-tok"])
def test_studio_rejects_invalid_api_token_before_launch(
    monkeypatch, capsys, tmp_path, bad_token: str
) -> None:
    monkeypatch.setenv("PLANALIGN_API_TOKEN", bad_token)

    with pytest.raises(SystemExit) as exc_info:
        studio._load_api_settings("127.0.0.1", tmp_path / ".env")

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "PLANALIGN_API_TOKEN" in out
    assert "16" in out
    if bad_token.strip():
        assert bad_token.strip() not in out


def test_studio_accepts_unset_or_valid_api_token(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    assert studio._load_api_settings("127.0.0.1", tmp_path / ".env").api_token is None

    monkeypatch.setenv("PLANALIGN_API_TOKEN", "test-studio-api-token")
    settings = studio._load_api_settings("127.0.0.1", tmp_path / ".env")
    assert settings.api_token == "test-studio-api-token"


def test_vite_config_uses_safe_host_defaults_and_explicit_allowlist() -> None:
    root = Path(__file__).parents[3]
    source = (root / "planalign_studio" / "vite.config.ts").read_text(encoding="utf-8")

    assert "env.PLANALIGN_API_HOST || '127.0.0.1'" in source
    assert "PLANALIGN_STUDIO_ALLOWED_HOSTS" in source
    assert "allowedHosts: true" not in source
    assert "host: '0.0.0.0'" not in source


def test_api_runner_defaults_to_loopback() -> None:
    root = Path(__file__).parents[3]
    source = (root / "planalign_api" / "run.py").read_text(encoding="utf-8")

    assert 'parser.add_argument("--host", default="127.0.0.1"' in source


def test_studio_reload_watches_evidence_pack_sources() -> None:
    root = Path(__file__).parents[3]
    source = (root / "planalign_cli" / "commands" / "studio.py").read_text(
        encoding="utf-8"
    )

    assert '"planalign_evidence"' in source
    assert '"planalign_ensemble"' in source


def test_vite_proxy_sends_the_api_its_own_host() -> None:
    # The API's Host allowlist relies on the proxy rewriting Host to its target.
    source = (
        Path(__file__).parents[3] / "planalign_studio" / "vite.config.ts"
    ).read_text()

    assert source.count("changeOrigin: true") == 2


def test_vite_server_refuses_framing() -> None:
    source = (
        Path(__file__).parents[3] / "planalign_studio" / "vite.config.ts"
    ).read_text(encoding="utf-8")

    assert "'X-Frame-Options': 'DENY'" in source
    assert "'Content-Security-Policy': \"frame-ancestors 'none'\"" in source
    assert "'X-Content-Type-Options': 'nosniff'" in source
    assert "'Referrer-Policy': 'no-referrer'" in source
    assert "headers: devHeaders" in source
    assert "headers: previewHeaders" in source
    assert "default-src 'self'; object-src 'none'" in source


def test_studio_launcher_does_not_forward_token_to_vite_env() -> None:
    source = (
        Path(__file__).parents[3] / "planalign_cli" / "commands" / "studio.py"
    ).read_text(encoding="utf-8")

    assert "VITE_PLANALIGN_API_TOKEN" not in source


def test_token_sign_in_notice_printed_only_when_token_configured(
    monkeypatch, capsys, tmp_path
) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)
    studio._print_token_sign_in_notice(_settings(tmp_path))
    assert capsys.readouterr().out == ""

    with_token = _settings(tmp_path, ("PLANALIGN_API_TOKEN=test-studio-api-token",))
    studio._print_token_sign_in_notice(with_token, api_only=True)
    assert capsys.readouterr().out == ""

    studio._print_token_sign_in_notice(with_token)
    out = capsys.readouterr().out
    assert "prompt" in out.lower()
    assert "test-studio-api-token" not in out


def test_studio_allows_the_origins_it_serves_from() -> None:
    origins = json.loads(studio._studio_cors_origins("10.0.0.5", 5180))

    assert origins == [
        "http://localhost:5180",
        "http://127.0.0.1:5180",
        "http://10.0.0.5:5180",
    ]
    assert json.loads(studio._studio_cors_origins("127.0.0.1", 5173)) == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]


def test_studio_origins_include_studio_allowed_hosts(monkeypatch) -> None:
    monkeypatch.setenv(
        "PLANALIGN_STUDIO_ALLOWED_HOSTS", "studio-box, ::1,.example.com,localhost"
    )

    origins = json.loads(studio._studio_cors_origins("127.0.0.1", 5173))

    assert origins == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://studio-box:5173",
        "https://studio-box:5173",
        "http://[::1]:5173",
        "https://[::1]:5173",
        "https://localhost:5173",
    ]


def test_studio_origins_parse_as_api_settings(monkeypatch) -> None:
    import planalign_api.config as api_config

    monkeypatch.setenv("PLANALIGN_STUDIO_ALLOWED_HOSTS", "studio-box")
    monkeypatch.setenv(
        "PLANALIGN_API_CORS_ORIGINS", studio._studio_cors_origins("10.0.0.5", 5173)
    )

    assert "https://studio-box:5173" in api_config.APISettings().cors_origins


def test_studio_prints_allowed_origins_only_beyond_loopback(capsys) -> None:
    origins = '["http://studio-box:5173"]'

    studio._print_allowed_origins("127.0.0.1", origins)
    assert capsys.readouterr().out == ""

    studio._print_allowed_origins("0.0.0.0", origins)
    assert "http://studio-box:5173" in capsys.readouterr().out


def test_api_launchers_disable_uvicorn_proxy_headers() -> None:
    # The API decides itself which proxies to trust (PLANALIGN_API_TRUSTED_PROXIES);
    # uvicorn's own rewriting would replace the direct peer before it can check.
    root = Path(__file__).parents[3]
    studio_source = (root / "planalign_cli" / "commands" / "studio.py").read_text()
    run_source = (root / "planalign_api" / "run.py").read_text()
    main_source = (root / "planalign_api" / "main.py").read_text()

    # Windows launches planalign_api.run, which sets proxy_headers=False itself.
    assert studio_source.count('"--no-proxy-headers"') == 1
    assert "proxy_headers=False" in run_source
    assert "proxy_headers=False" in main_source


def test_vite_dev_server_defaults_to_the_port_the_api_allows() -> None:
    source = (
        Path(__file__).parents[3] / "planalign_studio" / "vite.config.ts"
    ).read_text(encoding="utf-8")

    assert "port: 5173," in source
    assert "3000" not in source


def test_studio_names_the_setting_that_failed(monkeypatch, capsys, tmp_path) -> None:
    monkeypatch.delenv("PLANALIGN_API_TOKEN", raising=False)

    with pytest.raises(SystemExit):
        _settings(tmp_path, ("PLANALIGN_API_NOT_A_SETTING=1",))

    out = capsys.readouterr().out
    assert "planalign_api_not_a_setting: Extra inputs are not permitted" in out
