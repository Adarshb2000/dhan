"""Phase 14.4: record and show whether mail arrived over TLS; certificate name follows MAIL_MX_HOST."""

import asyncio
import smtplib
import ssl

import pytest
from cryptography import x509
from cryptography.x509.oid import NameOID
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.mail import service, smtp_server
from tests.test_phase_12_1 import DOMAIN, inbox_rows, make_mail, new_user, post_inbound


@pytest.fixture(autouse=True)
def mail_on(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "mail_domain", DOMAIN)
    monkeypatch.setattr(settings, "secrets_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "mail_mx_host", "")
    monkeypatch.setattr(settings, "mail_inbound_token", "s3cret")
    return tmp_path


@pytest.fixture
def maker(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


def _deliver(port, rcpt, raw, *, starttls):
    with smtplib.SMTP("127.0.0.1", port, timeout=10) as smtp:
        smtp.ehlo()
        if starttls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            smtp.starttls(context=ctx)
            smtp.ehlo()
        smtp.sendmail("sender@bank.example", [rcpt], raw)


async def test_smtp_records_negotiated_tls_version_or_none(client, session, maker):
    u = await new_user(client, session)
    server = await smtp_server.start_server(maker, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        await asyncio.wait_for(asyncio.to_thread(_deliver, port, u["address"], make_mail(), starttls=True), 30)
        await asyncio.wait_for(asyncio.to_thread(_deliver, port, u["address"], make_mail(), starttls=False), 30)
    finally:
        server.close()
        await server.wait_closed()
    rows = await inbox_rows(maker, u["id"])
    assert {r.transport_tls for r in rows} - {"none"} <= {"TLSv1.2", "TLSv1.3"}
    assert [r.transport_tls for r in rows].count("none") == 1 and len(rows) == 2


async def test_api_exposes_transport_tls(client, session, maker):
    u = await new_user(client, session)
    async with maker() as s:
        await service.ingest_raw(s, u["address"], make_mail(), source="smtp", transport_tls="TLSv1.3")
    async with maker() as s:
        await service.ingest_raw(s, u["address"], make_mail(), source="smtp", transport_tls="none")
    resp = await post_inbound(client, make_mail(), u["address"])
    assert resp.status_code == 202
    listed = (await client.get("/mail/messages", headers=u["headers"])).json()["items"]
    assert sorted(str(i["transport_tls"]) for i in listed) == ["None", "TLSv1.3", "none"]
    by_tls = {i["transport_tls"]: i["id"] for i in listed}
    for tls in ("TLSv1.3", "none", None):
        raw = (await client.get(f"/mail/messages/{by_tls[tls]}/raw", headers=u["headers"])).json()
        assert raw["transport_tls"] == tls


def _cert_name(folder):
    cert = x509.load_pem_x509_certificate((folder / "selfsigned.crt").read_bytes())
    cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    return cn, san


def test_certificate_named_after_mx_host_and_regenerated_only_on_change(monkeypatch, mail_on):
    folder = mail_on / "mail"
    smtp_server.build_tls_context()
    assert _cert_name(folder) == (DOMAIN, [DOMAIN])
    first = (folder / "selfsigned.crt").read_bytes()
    smtp_server.build_tls_context()
    assert (folder / "selfsigned.crt").read_bytes() == first  # same name: kept

    monkeypatch.setattr(settings, "mail_mx_host", "MX.Example.com.")
    smtp_server.build_tls_context()
    assert _cert_name(folder) == ("mx.example.com", ["mx.example.com"])
    second = (folder / "selfsigned.crt").read_bytes()
    assert second != first
    smtp_server.build_tls_context()
    assert (folder / "selfsigned.crt").read_bytes() == second
    assert (folder / "selfsigned.name").read_text() == "mx.example.com"
