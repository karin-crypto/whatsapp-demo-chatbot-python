"""The TLS clients this bot ships must reject the compromised emSign chain.

certifi 2025.1.31 still trusts emSign ECC Root CA - G3. That root cross-signs
emSign Root TLS CA - G3, which issued EM DV TLS CA - G3B. EM DV TLS CA - G3B is
a TLS issuing CA (CA:TRUE, pathlen 0, Certificate Sign, serverAuth) whose key
was compromised and whose certificate was revoked with reason cACompromise.
requests and httpx verify against certifi's bundle and do not enable CRL
checking, so OpenSSL accepts that chain.

These tests follow the session and client objects the bot uses and require
that chain to be rejected. They fail while the pinned bundle still trusts the
root, and they pass once that root is no longer in the bundle those clients
load. They do not open a network connection.
"""

from __future__ import annotations

import os
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path

import certifi
import requests
import urllib3.util.ssl_
from requests.adapters import _preloaded_ssl_context
from whatsapp_api_client_python.API import GreenAPI

import openai


FIXTURES = Path(__file__).parent / "fixtures"
INTERMEDIATE_PEM = FIXTURES / "em-dv-tls-ca-g3b.pem"
CROSS_PEM = FIXTURES / "emsign-root-tls-ca-g3-cross.pem"

# Public SHA-256 fingerprints of the two certificates above.
INTERMEDIATE_SHA256 = (
    "42C4ACCD12C4F59597925E1A08A7A90102608543809308D50EC427E118BA1493"
)
CROSS_SHA256 = (
    "3094025792039A68AF6E553686410BDAB7C0D4A36B9084CBA64202E35D6EBBDD"
)

# CA bundle overrides the product does not set. When they are set, requests
# and httpx load that file instead of certifi.
_CA_ENV_VARS = (
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


def _sha256_fingerprint(pem_path: Path) -> str:
    proc = subprocess.run(
        ["openssl", "x509", "-in", str(pem_path), "-noout", "-fingerprint", "-sha256"],
        check=True,
        capture_output=True,
        text=True,
    )
    fingerprint = proc.stdout.strip().split("=", 1)[1]
    return fingerprint.replace(":", "").upper()


def _extension_text(pem_path: Path) -> str:
    proc = subprocess.run(
        [
            "openssl",
            "x509",
            "-in",
            str(pem_path),
            "-noout",
            "-ext",
            "basicConstraints,keyUsage,extendedKeyUsage",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def _ca_ids(context: ssl.SSLContext) -> frozenset:
    identities = []
    for certificate in context.get_ca_certs():
        subject = tuple(tuple(rdn) for rdn in certificate["subject"])
        identities.append((subject, certificate["serialNumber"]))
    return frozenset(identities)


def _openssl_verify(cafile: str, certificate: Path, untrusted: Path | None = None) -> subprocess.CompletedProcess:
    command = ["openssl", "verify", "-CAfile", cafile]
    if untrusted is not None:
        command.extend(["-untrusted", str(untrusted)])
    command.append(str(certificate))
    # No -crl_check: requests and httpx do not set VERIFY_CRL_CHECK_LEAF or
    # VERIFY_CRL_CHECK_CHAIN, so path validation stops at the trust anchor.
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _extract_named_cert(cafile: str, label: str) -> str:
    text = Path(cafile).read_text(encoding="ascii")
    marker = f'# Label: "{label}"'
    start = text.find(marker)
    if start < 0:
        raise AssertionError(f"{cafile} has no {label} certificate")
    begin = text.find("-----BEGIN CERTIFICATE-----", start)
    end = text.find("-----END CERTIFICATE-----", begin)
    if begin < 0 or end < 0:
        raise AssertionError(f"{cafile} has a {label} label without a PEM block")
    return text[begin : end + len("-----END CERTIFICATE-----")] + "\n"


def _clear_ca_overrides() -> None:
    for name in _CA_ENV_VARS:
        os.environ.pop(name, None)


def _requests_cafile(session: requests.Session, url: str) -> str:
    """Return the CA file Session.request would load for url, without sending."""
    prepared = session.prepare_request(requests.Request("GET", url))
    settings = session.merge_environment_settings(
        prepared.url, {}, None, None, None
    )
    verify = settings["verify"]
    if verify is False:
        raise AssertionError(f"TLS verification is disabled for {url}")
    adapter = session.get_adapter(prepared.url)
    _host_params, pool_kwargs = adapter.build_connection_pool_key_attributes(
        prepared, verify, settings["cert"]
    )
    if pool_kwargs.get("cert_reqs") != "CERT_REQUIRED":
        raise AssertionError(
            f"{url} would not require a certificate ({pool_kwargs.get('cert_reqs')})"
        )
    if isinstance(verify, str):
        cafile = verify
        context = ssl.create_default_context(cafile=cafile)
    else:
        context = pool_kwargs.get("ssl_context")
        if context is not _preloaded_ssl_context:
            raise AssertionError(
                "HTTPS adapter is not using the requests certifi SSL context"
            )
        cafile = requests.utils.DEFAULT_CA_BUNDLE_PATH
        reloaded = urllib3.util.ssl_.create_urllib3_context()
        reloaded.load_verify_locations(cafile)
        if _ca_ids(context) != _ca_ids(reloaded):
            raise AssertionError(
                "preloaded SSL context does not match the certifi bundle it was loaded from"
            )
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise AssertionError(f"TLS context for {url} does not verify host certificates")
    crl_flags = ssl.VERIFY_CRL_CHECK_LEAF | ssl.VERIFY_CRL_CHECK_CHAIN
    if context.verify_flags & crl_flags:
        raise AssertionError(
            "client enabled CRL checking; this test's OpenSSL command would no longer match it"
        )
    return cafile


def _httpx_cafile(context: ssl.SSLContext) -> str:
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise AssertionError("OpenAI httpx context does not verify host certificates")
    crl_flags = ssl.VERIFY_CRL_CHECK_LEAF | ssl.VERIFY_CRL_CHECK_CHAIN
    if context.verify_flags & crl_flags:
        raise AssertionError(
            "OpenAI httpx context enabled CRL checking; this test's OpenSSL command would no longer match it"
        )
    cafile = certifi.where()
    reference = ssl.create_default_context(cafile=cafile)
    if _ca_ids(context) != _ca_ids(reference):
        raise AssertionError(
            "OpenAI httpx context is not the certifi bundle from certifi.where()"
        )
    return cafile


class EmsignEccG3TrustTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_ca_overrides()
        self.assertEqual(_sha256_fingerprint(INTERMEDIATE_PEM), INTERMEDIATE_SHA256)
        self.assertEqual(_sha256_fingerprint(CROSS_PEM), CROSS_SHA256)
        extensions = _extension_text(INTERMEDIATE_PEM)
        self.assertIn("CA:TRUE", extensions)
        self.assertIn("pathlen:0", extensions)
        self.assertIn("Certificate Sign", extensions)
        self.assertIn("TLS Web Server Authentication", extensions)

    def _assert_bundle_rejects_compromised_chain(self, cafile: str, origin: str) -> None:
        anchor = _extract_named_cert(cafile, "ISRG Root X1")
        with tempfile.NamedTemporaryFile("w", suffix=".pem", encoding="ascii") as anchor_file:
            anchor_file.write(anchor)
            anchor_file.flush()
            kept = _openssl_verify(cafile, Path(anchor_file.name))
        self.assertEqual(
            kept.returncode,
            0,
            f"{origin} no longer trusts an unrelated public root:\n{kept.stdout}{kept.stderr}",
        )
        compromised = _openssl_verify(cafile, INTERMEDIATE_PEM, CROSS_PEM)
        self.assertNotEqual(
            compromised.returncode,
            0,
            (
                f"{origin} accepted EM DV TLS CA - G3B via emSign ECC Root CA - G3 "
                f"({cafile}). Path validation does not consult CRLs, so a leaf "
                f"signed by this intermediate is trusted.\n"
                f"{compromised.stdout}{compromised.stderr}"
            ),
        )

    def test_greenapi_session_rejects_compromised_emsign_chain(self) -> None:
        # bot.py builds GreenAPIBot, which constructs this client. receiveNotification
        # and sendMessage both call GreenAPI.request on this session.
        api = GreenAPI("instance-placeholder", "token-placeholder")
        urls = (
            api.host
            + "/waInstance"
            + api.idInstance
            + "/receiveNotification/"
            + api.apiTokenInstance,
            api.host
            + "/waInstance"
            + api.idInstance
            + "/sendMessage/"
            + api.apiTokenInstance,
            api.media
            + "/waInstance"
            + api.idInstance
            + "/uploadFile/"
            + api.apiTokenInstance,
        )
        for url in urls:
            cafile = _requests_cafile(api.session, url)
            self._assert_bundle_rejects_compromised_chain(
                cafile, f"GreenAPI session for {url}"
            )

    def test_requests_get_rejects_compromised_emsign_chain(self) -> None:
        # requests.get is what spring_config.client.SpringConfigClient and
        # whatsapp_chatgpt_python.utils.media.download_media call. Each call
        # opens a new Session with the default verify flag.
        url = "https://api.green-api.com/"
        with requests.Session() as session:
            cafile = _requests_cafile(session, url)
        self._assert_bundle_rejects_compromised_chain(cafile, f"requests.get for {url}")

    def test_openai_client_rejects_compromised_emsign_chain(self) -> None:
        # WhatsappGptBot stores openai.OpenAI(api_key=...) and calls
        # chat.completions.create, which posts to this client's base URL.
        client = openai.OpenAI(api_key="placeholder")
        try:
            self.assertTrue(str(client.base_url).startswith("https://api.openai.com"))
            context = client._client._transport._pool._ssl_context
            cafile = _httpx_cafile(context)
        finally:
            client.close()
        self._assert_bundle_rejects_compromised_chain(
            cafile, "OpenAI httpx client for https://api.openai.com"
        )


if __name__ == "__main__":
    unittest.main()
