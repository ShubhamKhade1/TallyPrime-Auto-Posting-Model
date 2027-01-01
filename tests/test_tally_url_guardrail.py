"""Unit tests for TallyPrime port 9000 URL guardrail (localhost & trusted LAN only)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.tally_client import TallyClient, validate_tally_url


class TestValidateTallyUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:9000",
            "http://localhost:9000/",
            "https://localhost:9000",
            "http://127.0.0.1:9000",
            "http://127.0.0.2:9000",
            "http://[::1]:9000",
        ],
    )
    def test_allows_localhost_and_loopback_even_when_lan_disabled(self, url, monkeypatch):
        monkeypatch.setenv("ALLOW_LAN_TALLY", "false")
        assert validate_tally_url(url) == url.rstrip("/")
        assert validate_tally_url(url, allow_lan=False) == url.rstrip("/")

    @pytest.mark.parametrize(
        "url",
        [
            "http://192.168.1.50:9000",
            "http://10.0.0.12:9000",
            "http://172.16.4.20:9000",
            "http://169.254.10.20:9000",
            "http://[fe80::1]:9000",
            "http://[fc00::1]:9000",
            "http://tally-office.local:9000",
        ],
    )
    def test_allows_private_lan_and_dot_local_when_lan_enabled(self, url, monkeypatch):
        monkeypatch.setenv("ALLOW_LAN_TALLY", "true")
        assert validate_tally_url(url) == url.rstrip("/")

    @pytest.mark.parametrize(
        "url",
        [
            "http://192.168.1.50:9000",
            "http://10.0.0.12:9000",
            "http://tally-office.local:9000",
        ],
    )
    def test_rejects_lan_when_allow_lan_disabled(self, url, monkeypatch):
        monkeypatch.setenv("ALLOW_LAN_TALLY", "false")
        with pytest.raises(ValueError, match="Untrusted TallyPrime URL"):
            validate_tally_url(url)

    def test_allows_explicit_trusted_hosts_and_cidrs_via_env_and_kwargs(self, monkeypatch):
        monkeypatch.setenv("ALLOW_LAN_TALLY", "true")
        monkeypatch.setenv("TALLY_TRUSTED_HOSTS", "host.docker.internal, tally.lan")
        monkeypatch.setenv("TALLY_TRUSTED_CIDRS", "172.28.0.0/16")

        assert validate_tally_url("http://host.docker.internal:9000") == "http://host.docker.internal:9000"
        assert validate_tally_url("http://tally.lan:9000") == "http://tally.lan:9000"
        assert validate_tally_url("http://172.28.1.5:9000") == "http://172.28.1.5:9000"

        # Explicit kwargs override env
        assert (
            validate_tally_url(
                "http://custom-tally.internal:9000",
                allow_lan=True,
                trusted_hosts=["custom-tally.internal"],
            )
            == "http://custom-tally.internal:9000"
        )
        assert (
            validate_tally_url(
                "http://172.29.1.5:9000",
                allow_lan=True,
                trusted_cidrs=["172.29.0.0/16"],
            )
            == "http://172.29.1.5:9000"
        )

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "ftp://localhost:9000",
            "file:///etc/passwd",
            "http://",
            "http://0.0.0.0:9000",
            "http://8.8.8.8:9000",
            "http://1.1.1.1:9000",
            "http://172.32.0.1:9000",
            "http://evil.example.com:9000",
            "http://tally.attacker.org:9000",
            "http://.local:9000",
            "http://localhost:99999",
            r"http://evil.com\@localhost:9000",
            "http://user@localhost:9000",
            "http://user@evil.com@localhost:9000",
            "http://[::ffff:8.8.8.8]:9000",
            "http://[2002:0808:0808::1]:9000",
            "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]:9000",
            "http://local host:9000",
            "http://localhost:9000/\n",
            "http://localhost:9000\x7f",
        ],
    )
    def test_rejects_public_ips_domains_and_invalid_urls(self, bad_url):
        with pytest.raises(ValueError, match="Untrusted TallyPrime URL"):
            validate_tally_url(bad_url)

    def test_allows_ipv4_mapped_loopback_ipv6(self, monkeypatch):
        monkeypatch.setenv("ALLOW_LAN_TALLY", "false")
        assert validate_tally_url("http://[::ffff:127.0.0.1]:9000") == "http://[::ffff:127.0.0.1]:9000"

    def test_tally_client_validates_in_init_before_any_http_call(self):
        with (
            patch("src.tally_client.requests.get") as mock_get,
            patch("src.tally_client.requests.post") as mock_post,
        ):
            with pytest.raises(ValueError, match="Untrusted TallyPrime URL"):
                TallyClient(url="http://evil.example.com:9000")
            mock_get.assert_not_called()
            mock_post.assert_not_called()

    def test_tally_client_disables_http_redirects(self):
        client = TallyClient(url="http://localhost:9000")
        with patch("src.tally_client.requests.get") as mock_get:
            mock_get.return_value.ok = True
            mock_get.return_value.status_code = 200
            mock_get.return_value.text = "OK"
            client.check_connection()
            assert mock_get.call_args.kwargs.get("allow_redirects") is False

        with patch("src.tally_client.requests.post") as mock_post:
            mock_post.return_value.text = "<RESPONSE/>"
            mock_post.return_value.raise_for_status.return_value = None
            client.send_xml("<ENVELOPE/>")
            assert mock_post.call_args.kwargs.get("allow_redirects") is False
