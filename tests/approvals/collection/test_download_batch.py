from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.oa.approvals.collection.downloads import DownloadSources, download_resources
from apps.oa.approvals.sources.download_errors import (
    Downloaded,
    DownloadError,
    Failed,
    Unavailable,
)
from apps.oa.runtime import control
from tests.approvals.source_fakes import download_sources


def test_complete_download_distinguishes_unavailable_from_failure(tmp_path):
    calls = []

    class Transfer:
        def normalize_download_url(self, url, **_options):
            return url

        def direct(self, resource, **_options):
            calls.append(("direct", resource["id"]))
            return (
                Unavailable()
                if resource["id"] == "fallback"
                else Failed(DownloadError("attachment_download_failed", "下载超时"))
            )

        def browser(self, resource, *, dest_dir, **_options):
            calls.append(("browser", resource["id"]))
            path = dest_dir / "recorded.txt"
            path.write_text("recorded content")
            return Downloaded(path)

    result = download_resources(
        [{"id": name, "downloadUrl": "/" + name} for name in ("failed", "fallback")],
        sources=DownloadSources(Transfer(), None),
        dest_dir=tmp_path / "downloads",
        timeout_sec=1,
        allow_browser_download=True,
    )
    assert result.disposition == "partial"
    assert [item["resource_id"] for item in result.items] == ["fallback"]
    assert [(error.code, error.message) for error in result.errors] == [
        ("attachment_download_failed", "下载超时")
    ]
    assert set(calls[:2]) == {("direct", "failed"), ("direct", "fallback")}
    assert calls[2:] == [("browser", "fallback")]


@pytest.mark.parametrize(
    "gate, expected",
    [
        ("identity", "attachment_resource_identity_conflict"),
        ("authorization", "attachment_download_disabled"),
        ("stop", "oa_run_stopped"),
    ],
)
def test_complete_download_rejects_before_source_io(
    tmp_path, monkeypatch, gate, expected
):
    def forbidden(*_args, **_options):
        pytest.fail("source_io_before_download_admission")

    sources = download_sources(forbidden, browser=forbidden)
    sources = DownloadSources(sources.transfer, SimpleNamespace(snapshot=forbidden))
    targets = [
        {
            "id": "first",
            "downloadUrl": "/first",
            "_invoice_original": {"synthetic": "source"},
        }
    ]
    if gate == "identity":
        targets.append({**targets[0], "downloadUrl": "/second"})
    monkeypatch.setattr(control, "stop_requested", lambda: gate == "stop")
    result = download_resources(
        targets,
        sources=sources,
        dest_dir=tmp_path / "downloads",
        timeout_sec=1,
        allow_browser_download=gate != "authorization",
    )
    assert result.disposition == "blocked"
    assert result.items == ()
    assert result.errors[0].code == expected


def test_fatal_result_keeps_order_and_waits_for_all_direct_transfers(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OA_ATTACHMENT_DOWNLOAD_CONCURRENCY", "1")
    calls = []

    def direct(resource, *, dest_dir, **_options):
        name = resource["id"]
        calls.append(("direct", name))
        if name == "ordinary":
            return Failed(
                DownloadError("attachment_download_failed", "ordinary failure")
            )
        if name == "fallback":
            return Unavailable()
        if name == "fatal":
            return Failed(
                DownloadError("oa_session_expired", "recorded session failure")
            )
        path = dest_dir / "later.txt"
        path.write_text("later evidence")
        return Downloaded(path)

    def browser(resource, *, dest_dir, **_options):
        calls.append(("browser", resource["id"]))
        path = dest_dir / "fallback.txt"
        path.write_text("fallback evidence")
        return Downloaded(path)

    names = ["ordinary", "fallback", "fatal", "later"]
    result = download_resources(
        [{"id": name, "downloadUrl": "/" + name} for name in names],
        sources=download_sources(direct, browser=browser),
        dest_dir=tmp_path / "downloads",
        timeout_sec=1,
        allow_browser_download=True,
    )
    assert result.disposition == "partial"
    assert [item["resource_id"] for item in result.items] == ["fallback"]
    assert [error.code for error in result.errors] == [
        "oa_session_expired",
        "attachment_download_failed",
    ]
    assert calls == [("direct", name) for name in names] + [("browser", "fallback")]
    assert [path.read_text() for path in (tmp_path / "downloads").rglob("later.txt")] == ["later evidence"]


def test_cache_write_failure_does_not_change_download_result(tmp_path, monkeypatch):
    cache_directory = tmp_path / "not-a-sqlite-file"
    cache_directory.mkdir()
    monkeypatch.setenv("OA_FINANCE_PREAUDIT_CACHE_DB", str(cache_directory))

    def direct(_resource, *, dest_dir, **_options):
        path = dest_dir / "recorded.txt"
        path.write_text("recorded evidence")
        return Downloaded(path)

    result = download_resources(
        [{"id": "one", "downloadUrl": "/one"}],
        sources=download_sources(direct),
        dest_dir=tmp_path / "downloads",
        timeout_sec=1,
        allow_browser_download=True,
    )
    assert result.disposition == "complete"
    assert result.errors == ()
    assert result.items[0]["resource_id"] == "one"
    assert Path(result.items[0]["path"]).read_text() == "recorded evidence"


@pytest.mark.parametrize("browser_only", [False, True])
@pytest.mark.parametrize("transient", [False, True])
def test_ofd_error_body_is_not_a_download_or_cached(tmp_path, monkeypatch, browser_only, transient):
    from io import BytesIO
    from zipfile import ZipFile
    from apps.oa.approvals.collection import cache

    monkeypatch.setenv("OA_FINANCE_PREAUDIT_CACHE_DB", str(tmp_path / "cache.sqlite3"))
    error_body = '{"succ_flag":"0","error_msg":"查询失败，请稍后重试","timestamp":1}'.encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("Doc_0/Pages/Page_0/Content.xml", "<Page><TextCode>synthetic invoice body</TextCode></Page>")
    good_body = buffer.getvalue()
    calls = []
    bad_paths = []

    def obtain(resource, *, dest_dir, **_options):
        calls.append(resource["id"])
        path = dest_dir / resource["name"]
        good = resource["id"] == "other" or (transient and calls.count("receipt") == 2)
        path.write_bytes(good_body if good else error_body)
        if not good:
            bad_paths.append(path)
        return Downloaded(path)

    def direct(resource, **options):
        return Unavailable() if browser_only else obtain(resource, **options)

    result = download_resources(
        [{"id": key, "name": f"{key}.ofd", "downloadUrl": f"/{key}"} for key in ("receipt", "other")],
        sources=download_sources(direct, browser=obtain if browser_only else None),
        dest_dir=tmp_path / "downloads", timeout_sec=1, allow_browser_download=True,
        request_id="request", flow_key="travel_expense",
    )

    assert calls.count("receipt") == 2 and calls.count("other") == 1
    assert all(path.read_bytes() == error_body for path in bad_paths)
    cached = cache.latest_attachment_file("request", "travel_expense", "receipt")
    if transient:
        assert result.disposition == "complete" and not result.errors
        assert cached and (tmp_path / "downloads" / cached["path"]).read_bytes() == good_body
        recovered = next(item for item in result.items if item["resource_id"] == "receipt")
        assert recovered["download_diagnostics"][0]["attempt"] == 1
    else:
        assert result.disposition == "partial" and not cached
        assert [item["resource_id"] for item in result.items] == ["other"]
        error, = result.errors
        assert error.code == "attachment_source_query_failed"
        assert [(row["stage"], row["file_ref"], row["attempt"]) for row in error.diagnostics] == [
            ("attachment_download", "receipt", 1), ("attachment_download", "receipt", 2)]
        assert all("error_msg" not in row for row in error.diagnostics)


def test_cached_invalid_ofd_is_refetched_without_a_retry_for_unrecognized_bytes(tmp_path, monkeypatch):
    from apps.oa.approvals.collection import cache

    monkeypatch.setenv("OA_FINANCE_PREAUDIT_CACHE_DB", str(tmp_path / "cache.sqlite3"))
    old = tmp_path / "previous.ofd"
    old.write_bytes(b"not a ZIP")
    cache.record_attachment_file(request_id="request", flow_key="travel_expense", resource_key="receipt",
                                 entry_json={"path": str(old)})
    calls = []

    def direct(resource, *, dest_dir, **_options):
        calls.append(resource["id"])
        path = dest_dir / "fresh.ofd"
        path.write_bytes(b"still not a ZIP")
        return Downloaded(path)

    result = download_resources(
        [{"id": "receipt", "name": "receipt.ofd", "downloadUrl": "/receipt"}],
        sources=download_sources(direct), dest_dir=tmp_path / "downloads",
        timeout_sec=1, allow_browser_download=True, request_id="request", flow_key="travel_expense",
        reuse_cache=True,
    )

    assert calls == ["receipt"]
    assert not result.items
    assert result.errors[0].diagnostics[0]["reason"] == "ofd_invalid_container"
    assert old.read_bytes() == b"not a ZIP"


@pytest.mark.parametrize("packaged", [False, True])
def test_invalid_ofd_zip_is_never_published_to_cache(tmp_path, monkeypatch, packaged):
    from io import BytesIO
    from zipfile import ZipFile
    from apps.oa.approvals.collection import cache

    monkeypatch.setenv("OA_FINANCE_PREAUDIT_CACHE_DB", str(tmp_path / "cache.sqlite3"))
    invalid_ofd = BytesIO()
    with ZipFile(invalid_ofd, "w") as archive:
        archive.writestr("ordinary.txt", "not an OFD")
    archived = BytesIO()
    with ZipFile(archived, "w") as archive:
        archive.writestr("invoice.ofd", invalid_ofd.getvalue())
        archive.writestr("notes.txt", "other evidence")

    def direct(resource, *, dest_dir, **_options):
        path = dest_dir / resource["name"]
        path.write_bytes(archived.getvalue() if packaged else invalid_ofd.getvalue())
        return Downloaded(path)

    result = download_resources(
        [{"id": "receipt", "name": "receipt.zip" if packaged else "receipt.ofd", "downloadUrl": "/receipt"}],
        sources=download_sources(direct), dest_dir=tmp_path / "downloads",
        timeout_sec=1, allow_browser_download=True, request_id="request", flow_key="travel_expense",
    )

    assert result.disposition == "partial" and not result.items
    error, = result.errors
    assert error.diagnostics[0]["reason"] == "ofd_invalid_container"
    assert error.diagnostics[0]["stage"] == ("attachment_archive_child" if packaged else "attachment_download")
    assert not cache.latest_attachment_file("request", "travel_expense", "receipt")


def test_reused_archive_validates_newly_extracted_children(tmp_path, monkeypatch):
    from zipfile import ZipFile

    monkeypatch.setenv("OA_FINANCE_PREAUDIT_CACHE_DB", str(tmp_path / "cache.sqlite3"))

    def direct(resource, *, dest_dir, **_options):
        saved = dest_dir / resource["name"]
        with ZipFile(saved, "w") as archive:
            archive.writestr("notes.txt", "valid extracted material")
        return Downloaded(saved)

    def download(sources, *, reuse_cache=False):
        return download_resources(
            [{"id": "receipt", "name": "receipt.zip", "downloadUrl": "/receipt"}],
            sources=sources, dest_dir=tmp_path / "downloads", timeout_sec=1, allow_browser_download=True,
            request_id="request", flow_key="travel_expense", reuse_cache=reuse_cache,
        )

    first = download(download_sources(direct))
    assert first.disposition == "complete"
    with ZipFile(first.items[0]["path"], "w") as archive:
        archive.writestr("fake.ofd", "not an OFD container")

    def unexpected(*args, **kwargs):
        pytest.fail("cached archive should be revalidated rather than downloaded from the source")

    second = download(download_sources(unexpected), reuse_cache=True)
    assert second.disposition == "partial" and not second.items
    assert second.errors[0].diagnostics[0]["reason"] == "ofd_invalid_container"


@pytest.mark.parametrize("damage", ["crc", "deflate", "xml_encoding"])
def test_ofd_with_a_corrupt_page_is_not_cached_as_readable(tmp_path, damage):
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

    buffer = BytesIO()
    page = "Doc_0/Pages/Page_0/Content.xml"
    first = "<Page><TextCode>FIRST</TextCode></Page>"
    if damage == "xml_encoding":
        first = '<?xml version="1.0" encoding="x-invalid"?>' + first
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED if damage == "deflate" else ZIP_STORED) as archive:
        archive.writestr(page, first)
        archive.writestr("Doc_0/Pages/Page_1/Content.xml", "<Page><TextCode>SECOND</TextCode></Page>")
    broken = buffer.getvalue()
    if damage == "crc":
        broken = broken.replace(b"FIRST", b"THIRD")
    if damage == "deflate":
        offset = 30 + len(page)
        broken = broken[:offset] + b"\xff" + broken[offset + 1:]

    def direct(resource, *, dest_dir, **_options):
        path = dest_dir / resource["name"]
        path.write_bytes(broken)
        return Downloaded(path)

    result = download_resources(
        [{"id": "receipt", "name": "receipt.ofd", "downloadUrl": "/receipt"}],
        sources=download_sources(direct), dest_dir=tmp_path / "downloads",
        timeout_sec=1, allow_browser_download=True,
    )
    assert result.disposition == "partial" and not result.items
    assert result.errors[0].diagnostics[0]["reason"] == "ofd_xml_member_unreadable"
