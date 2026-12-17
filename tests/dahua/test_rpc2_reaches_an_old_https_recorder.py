"""RPC2 offers a device the same ciphers as every other request (#1301).

An XVR5116HS-I3 serving HTTPS accepts one cipher, AES256-GCM-SHA384 over TLS 1.2,
which uses RSA key exchange. Python leaves that out of its own list, and
aiohttp's `ssl=False` uses Python's list. So live view, polling and sensors
worked, and opening a day of recordings failed in the handshake.

The server here is that recorder as far as TLS goes, so the test is of the
handshake and not of which object was handed to a constructor.
"""

import datetime
import ssl

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from custom_components.dahua import host
from custom_components.dahua.client import DahuaClient

RECORDERS_ONLY_CIPHER = "AES256-GCM-SHA384"


@pytest.fixture
async def recorder(tmp_path, socket_enabled):
    """An HTTPS server that takes the recorder's one cipher and nothing else."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "recorder")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "recorder.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers(RECORDERS_ONLY_CIPHER)

    async def login(request):
        cipher, _, _ = request.transport.get_extra_info("cipher")
        return web.json_response({"cipher": cipher})

    app = web.Application()
    app.router.add_post("/RPC2_Login", login)
    server = TestServer(app, scheme="https")
    await server.start_server(ssl=context)
    yield server.make_url("/RPC2_Login")
    await server.close()


async def test_rpc2_reaches_a_recorder_that_only_takes_rsa_key_exchange(recorder):
    async with DahuaClient._new_rpc2_session() as session:
        async with session.post(recorder, json={}) as response:
            assert await response.json() == {"cipher": RECORDERS_ONLY_CIPHER}


async def test_pythons_own_ciphers_do_not_reach_it(recorder):
    """Without this the test above could pass against a server that takes
    anything, and prove nothing. The server may hang up before its TLS alert is
    read, so this is the wider of aiohttp's two errors."""
    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        with pytest.raises(aiohttp.ClientConnectorError):
            await session.post(recorder, json={})


async def test_rpc2_and_cgi_share_one_set_of_tls_settings():
    """Two copies are how they came to differ."""
    async with DahuaClient._new_rpc2_session() as session:
        assert session.connector._ssl is host.SSL_CONTEXT


async def test_the_rpc2_session_still_keeps_a_cookie_from_a_bare_address():
    async with DahuaClient._new_rpc2_session() as session:
        assert session.cookie_jar._unsafe is True
