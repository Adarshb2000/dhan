"""Phase 22.3: several mbox files, zip exports (Apple Mail), limits from settings, disk check."""

import errno
import io
import os
import resource
import zipfile
from collections import namedtuple
from pathlib import Path

from sqlalchemy import select, update

from app.config import settings
from app.mail import importer, service
from app.models import MailImport
from tests.test_phase_16_4 import (  # noqa: F401 — fixtures
    files_left,
    get_import,
    inbox,
    mail_dated,
    mail_on,
    maker,
    make_mbox,
    new_user,
    put_chunk,
    run_jobs,
    start,
)

DATE = "Fri, 05 Dec 2025 10:00:00 +0530"


def mbox_of(tmp_path: Path, subjects: list[str]) -> bytes:
    return make_mbox(tmp_path / f"{os.urandom(4).hex()}.mbox", [mail_dated(DATE, subject=s) for s in subjects])


def make_zip(members: dict[str, bytes], method=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


async def upload(client, headers, kind, contents, chunk=1500):
    """Declare, send in chunks, complete. Returns the response of the first refusal, else of "complete"."""
    resp = await start(client, headers, kind, [len(c) for c in contents])
    if resp.status_code != 201:
        return resp
    iid = resp.json()["id"]
    for n, content in enumerate(contents):
        for offset in range(0, len(content), chunk):
            put = await put_chunk(client, headers, iid, n, offset, content[offset : offset + chunk])
            assert put.status_code == 200, put.text
    return await client.post(f"/mail/imports/{iid}/complete", headers=headers)


def record_subjects(monkeypatch) -> list[str]:
    seen: list[str] = []
    real = service.store_raw

    async def spy(session, recipient, raw, **kw):
        for line in raw.splitlines():
            if line.startswith(b"Subject: "):
                seen.append(line[9:].decode())
        return await real(session, recipient, raw, **kw)

    monkeypatch.setattr(service, "store_raw", spy)
    return seen


# --------------------------------------------------------------------------- several mbox files


async def test_two_mbox_files_store_every_message_in_order(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    first = mbox_of(mail_on, ["a0", "a1"])
    second = mbox_of(mail_on, ["b0", "b1", "b2"])
    seen = record_subjects(monkeypatch)
    resp = await upload(client, u["headers"], "mbox", [first, second])
    assert resp.status_code == 202, resp.text
    assert sorted(p.name for p in files_left(mail_on)) == ["mail-0000.mbox", "mail-0001.mbox"]
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["total"], done["stored"]) == ("done", 5, 5)
    assert seen == ["a0", "a1", "b0", "b1", "b2"]
    assert files_left(mail_on) == []


async def test_resume_from_the_middle_crosses_the_file_boundary(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await upload(client, u["headers"], "mbox", [mbox_of(mail_on, ["a0", "a1"]), mbox_of(mail_on, ["b0", "b1", "b2"])])
    async with maker() as s:
        await s.execute(update(MailImport).where(MailImport.id == resp.json()["id"]).values(position=1))
        await s.commit()
    seen = record_subjects(monkeypatch)
    await run_jobs(maker)
    assert seen == ["a1", "b0", "b1", "b2"]
    assert (await get_import(client, u["headers"], resp.json()["id"]))["status"] == "done"


# --------------------------------------------------------------------------- zip


async def test_zip_with_apple_mail_folders_imports_both_mailboxes_and_ignores_the_rest(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    archive = make_zip(
        {
            "A.mbox/mbox": mbox_of(mail_on, ["a0", "a1"]),
            "A.mbox/table_of_contents": b"<toc/>",
            "B.mbox/mbox": mbox_of(mail_on, ["b0"]),
            "B.mbox/Info.plist": b"plist",
            "__MACOSX/A.mbox/._mbox": b"junk",
            "notes.txt": b"hello",
        }
    )
    seen = record_subjects(monkeypatch)
    resp = await upload(client, u["headers"], "zip", [archive])
    assert resp.status_code == 202, resp.text
    assert [p.name for p in files_left(mail_on)] == ["upload.zip"]
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["total"], done["stored"], done["error"]) == ("done", 3, 3, None)
    assert seen == ["a0", "a1", "b0"]
    assert files_left(mail_on) == []


async def test_zip_member_paths_never_name_a_file(tmp_path):
    folder = tmp_path / "import"
    folder.mkdir()
    (tmp_path / "evil.mbox").write_bytes(b"x")
    mbox = mbox_of(tmp_path, ["x"])
    (folder / "upload.zip").write_bytes(
        make_zip({"../evil.mbox": mbox, "/abs/path/evil2.mbox": mbox, "..\\win\\evil3.eml": b"From: a\n\nb\n"})
    )
    importer._unpack_zip(folder, 10_000_000)
    assert sorted(p.name for p in folder.iterdir()) == [".unpacked", "mail-0000.mbox", "mail-0001.mbox"]
    assert (tmp_path / "evil.mbox").read_bytes() == b"x"  # the file outside was not touched
    assert not (tmp_path.parent / "evil.mbox").exists()


async def test_zip_with_only_eml_members_unpacks_them_in_order(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    archive = make_zip({f"mails/{i}.eml": mail_dated(DATE, subject=f"e{i}") for i in (3, 1, 2)})
    seen = record_subjects(monkeypatch)
    resp = await upload(client, u["headers"], "zip", [archive])
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["stored"]) == ("done", 3)
    assert sorted(seen) == ["e1", "e2", "e3"]


async def test_zip_bomb_ratio_fails_the_import_and_removes_files(client, session, maker, mail_on):
    u = await new_user(client, session)
    archive = make_zip({"X.mbox/mbox": b"\0" * 5_000_000})
    assert len(archive) < 5_000_000 / importer.MAX_RATIO
    resp = await upload(client, u["headers"], "zip", [archive])
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and "packed far tighter" in done["error"]
    assert files_left(mail_on) == []


async def test_zip_over_the_unpacked_total_fails(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    archive = make_zip({"a.mbox": os.urandom(3000), "b.mbox": os.urandom(3000)}, zipfile.ZIP_STORED)
    resp = await upload(client, u["headers"], "zip", [archive])
    monkeypatch.setattr(settings, "mail_import_max_bytes", 5000)  # below the unpacked 6000, above nothing declared
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and done["error"] == "The zip holds more than the import limit (MAIL_IMPORT_MAX_BYTES)"
    assert files_left(mail_on) == []


async def test_zip_with_headers_that_understate_sizes_is_refused(tmp_path):
    folder = tmp_path / "import"
    folder.mkdir()
    (folder / "upload.zip").write_bytes(make_zip({"a.mbox": os.urandom(3000), "b.mbox": os.urandom(3000)}, zipfile.ZIP_STORED))
    real = zipfile.ZipFile.infolist

    def lying(self):
        infos = real(self)
        for i in infos:
            i.file_size = 1  # the declared sizes understate what is really in the zip
        return infos

    zipfile.ZipFile.infolist = lying
    try:
        try:
            importer._unpack_zip(folder, 4000)
        except importer.ZipRefused:  # the real byte count is what is checked; zipfile also rejects the mismatch
            assert not (folder / ".unpacked").exists()
        else:
            raise AssertionError("expected ZipRefused")
    finally:
        zipfile.ZipFile.infolist = real


async def test_encrypted_member_fails_with_a_reason(client, session, maker, mail_on):
    u = await new_user(client, session)
    archive = bytearray(make_zip({"a.mbox": mbox_of(mail_on, ["x"])}))
    central = archive.index(b"PK\x01\x02")
    archive[central + 8] |= 0x01  # general purpose bit 0: encrypted
    resp = await upload(client, u["headers"], "zip", [bytes(archive)])
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert done["status"] == "failed" and done["error"] == "The zip is password protected"
    assert files_left(mail_on) == []


async def test_zip_with_nothing_usable_and_a_broken_zip_fail_with_reasons(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await upload(client, u["headers"], "zip", [make_zip({"A.mbox/table_of_contents": b"toc", "readme.txt": b"hi"})])
    await run_jobs(maker)
    first = await get_import(client, u["headers"], resp.json()["id"])
    assert first["status"] == "failed" and first["error"] == "The zip holds no mailbox (.mbox) or .eml files"
    resp = await upload(client, u["headers"], "zip", [b"this is not a zip file at all"])
    await run_jobs(maker)
    second = await get_import(client, u["headers"], resp.json()["id"])
    assert second["status"] == "failed" and second["error"] == "The zip could not be read"
    assert files_left(mail_on) == []


async def test_an_interrupted_unpack_is_redone(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    archive = make_zip({"A.mbox/mbox": mbox_of(mail_on, ["a0", "a1"])})
    resp = await upload(client, u["headers"], "zip", [archive])
    (zip_file,) = files_left(mail_on)
    (zip_file.parent / "mail-0007.mbox").write_bytes(b"half written")  # no marker: the earlier unpack did not finish
    seen = record_subjects(monkeypatch)
    await run_jobs(maker)
    assert seen == ["a0", "a1"]
    assert (await get_import(client, u["headers"], resp.json()["id"]))["status"] == "done"


async def test_an_unpacked_import_is_not_unpacked_again(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await upload(client, u["headers"], "zip", [make_zip({"A.mbox/mbox": mbox_of(mail_on, ["a0", "a1"])})])
    (zip_file,) = files_left(mail_on)
    importer._unpack_zip(zip_file.parent, 10_000_000)  # the state after a restart: unpacked, zip gone
    assert not zip_file.exists()
    await run_jobs(maker)
    assert (await get_import(client, u["headers"], resp.json()["id"]))["stored"] == 2


# --------------------------------------------------------------------------- limits and refusals


async def test_declared_size_over_the_limit_is_413_with_both_numbers(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_import_max_bytes", 2 * 1024 * 1024)
    resp = await start(client, u["headers"], "eml", [1024 * 1024, 1536 * 1024])
    assert resp.status_code == 413
    assert resp.json()["detail"] == "The files add up to 2.5 MB; the limit is 2.0 MB (MAIL_IMPORT_MAX_BYTES)"
    assert (await client.get("/mail/imports", headers=u["headers"])).json() == []


async def test_messages_over_the_limit_are_skipped_with_the_setting_named(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_import_max_messages", 2)
    resp = await upload(client, u["headers"], "mbox", [mbox_of(mail_on, ["a", "b"]), mbox_of(mail_on, ["c", "d"])])
    await run_jobs(maker)
    done = await get_import(client, u["headers"], resp.json()["id"])
    assert (done["status"], done["total"], done["stored"], done["skipped"]) == ("done", 4, 2, 2)
    (reason,) = done["skipped_reasons"]
    assert "2" in reason and "MAIL_IMPORT_MAX_MESSAGES" in reason


async def test_limits_endpoint_reports_the_settings(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    monkeypatch.setattr(settings, "mail_import_max_bytes", 12345)
    monkeypatch.setattr(settings, "mail_import_max_messages", 77)
    resp = await client.get("/mail/imports/limits", headers=u["headers"])
    assert resp.status_code == 200
    assert resp.json() == {"max_bytes": 12345, "max_messages": 77, "max_mbox_files": 50, "max_eml_files": 500}
    assert (await client.get("/mail/imports/limits")).status_code in (401, 403)


async def test_not_enough_disk_is_507(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(importer.shutil, "disk_usage", lambda path: usage(10**12, 10**12 - 1000, 1000))
    resp = await start(client, u["headers"], "mbox", [800])
    assert resp.status_code == 507
    assert resp.json()["detail"] == "Not enough free disk space: the import needs about 0.0 MB free"
    monkeypatch.setattr(importer.shutil, "disk_usage", lambda path: usage(10**12, 10**12 - 1600, 1600))
    assert (await start(client, u["headers"], "mbox", [800])).status_code == 201
    assert (await client.get("/mail/imports", headers=u["headers"])).json()[0]["status"] == "uploading"


async def test_too_many_mbox_files_and_bad_zip_counts_say_why(client, session, maker, mail_on):
    u = await new_user(client, session)
    resp = await start(client, u["headers"], "mbox", [1] * 51)
    assert resp.status_code == 422 and resp.json()["detail"] == "Choose up to 50 .mbox files at a time (you chose 51)"
    resp = await start(client, u["headers"], "eml", [1] * 501)
    assert resp.status_code == 422 and resp.json()["detail"] == "Choose up to 500 .eml files at a time (you chose 501)"
    resp = await start(client, u["headers"], "zip", [5, 5])
    assert resp.status_code == 422 and resp.json()["detail"] == "Choose one .zip file at a time"
    resp = await start(client, u["headers"], "rar", [5])
    assert resp.status_code == 422
    assert (await start(client, u["headers"], "mbox", [1] * 50)).status_code == 201
    assert files_left(mail_on) == []


# --------------------------------------------------------------------------- review round 1


def test_many_mailboxes_do_not_need_a_file_descriptor_each(tmp_path):
    folder = tmp_path / "import"
    folder.mkdir()
    boxes = 200
    members = {
        f"M{i}.mbox/mbox": b"From a@b Mon Jan  1 00:00:00 2024\nSubject: s%d\nMessage-ID: <%d@x>\n\nhi\n\n" % (i, i)
        for i in range(boxes)
    }
    members.update({f"M{i}.mbox/table_of_contents": b"toc" for i in range(boxes)})
    (folder / "upload.zip").write_bytes(make_zip(members))
    importer._unpack_zip(folder, 10**9)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, hard))
    try:
        source = importer._Source(folder)
        try:
            assert source.count == boxes
            subjects = [b"Subject: s" in (source.read(i) or b"") for i in range(boxes)]
            assert all(subjects)
            assert b"Subject: s150" in source.read(150) and b"Subject: s3" in source.read(3)  # back and forth
        finally:
            source.close()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


async def test_crash_after_the_marker_keeps_the_import_and_drops_the_leftover_zip(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    resp = await upload(client, u["headers"], "zip", [make_zip({"A.mbox/mbox": mbox_of(mail_on, ["a0", "a1"])})])
    (zip_file,) = files_left(mail_on)
    folder = zip_file.parent
    real_unlink = Path.unlink

    def crash_on_zip(self, missing_ok=False):
        if self.name == "upload.zip":
            raise KeyboardInterrupt  # the process dies between the marker and the delete
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", crash_on_zip)
    try:
        importer._unpack_zip(folder, 10**9)
    except KeyboardInterrupt:
        pass
    monkeypatch.setattr(Path, "unlink", real_unlink)
    assert (folder / ".unpacked").exists() and zip_file.exists()  # both there: nothing was lost
    seen = record_subjects(monkeypatch)
    await run_jobs(maker)
    assert seen == ["a0", "a1"]
    assert (await get_import(client, u["headers"], resp.json()["id"]))["status"] == "done"
    assert files_left(mail_on) == []


def test_marker_with_a_leftover_zip_only_deletes_the_zip(tmp_path):
    (tmp_path / "upload.zip").write_bytes(b"x")
    (tmp_path / ".unpacked").write_bytes(b"")
    (tmp_path / "mail-0000.mbox").write_bytes(b"")
    importer.prepare_zip(tmp_path, 10**9)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".unpacked", "mail-0000.mbox"]


def test_no_space_while_unpacking_says_so(tmp_path, monkeypatch):
    (tmp_path / "upload.zip").write_bytes(make_zip({"A.mbox/mbox": b"From a@b\n\nx\n"}))

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(importer.os, "fsync", full)
    try:
        importer._unpack_zip(tmp_path, 10**9)
    except importer.ZipRefused as exc:
        assert str(exc) == "Not enough free disk space to unpack the zip"
    else:
        raise AssertionError("expected ZipRefused")


def test_zip_with_too_many_eml_members_or_entries_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_import_max_messages", 3)
    (tmp_path / "upload.zip").write_bytes(make_zip({f"{i}.eml": b"Subject: x\n\nb\n" for i in range(4)}))
    try:
        importer._unpack_zip(tmp_path, 10**9)
    except importer.ZipRefused as exc:
        assert str(exc) == "The zip holds more than 3 .eml files"
    else:
        raise AssertionError("expected ZipRefused")
    assert not (tmp_path / ".unpacked").exists()
    (tmp_path / "upload.zip").write_bytes(make_zip({f"d{i}/": b"" for i in range(importer.ZIP_ENTRY_SLACK + 4)}))
    try:
        importer._unpack_zip(tmp_path, 10**9)
    except importer.ZipRefused as exc:
        assert str(exc) == f"The zip holds more than {3 + importer.ZIP_ENTRY_SLACK:,} files"
    else:
        raise AssertionError("expected ZipRefused")


async def test_zip_disk_check_is_three_times_the_zip_or_zip_plus_the_limit(client, session, maker, mail_on, monkeypatch):
    u = await new_user(client, session)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(settings, "mail_import_max_bytes", 10_000)
    monkeypatch.setattr(importer.shutil, "disk_usage", lambda path: usage(10**12, 0, 2999))
    resp = await start(client, u["headers"], "zip", [1000])  # 3 x 1000 = 3000 > 2999 free
    assert resp.status_code == 507
    monkeypatch.setattr(importer.shutil, "disk_usage", lambda path: usage(10**12, 0, 3000))
    assert (await start(client, u["headers"], "zip", [1000])).status_code == 201
    await client.post(f"/mail/imports/{(await client.get('/mail/imports', headers=u['headers'])).json()[0]['id']}/cancel", headers=u["headers"])
    monkeypatch.setattr(importer.shutil, "disk_usage", lambda path: usage(10**12, 0, 12_999))
    resp = await start(client, u["headers"], "zip", [9000])  # min(9000 + 10000, 27000) = 19000 > 12999
    assert resp.status_code == 507
