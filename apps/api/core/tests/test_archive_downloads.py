import hashlib
import time
from datetime import timedelta
from urllib.parse import quote, urlsplit
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

from core.models import Account, ArchiveJob

pytestmark = pytest.mark.django_db
CONTENT = b"isolated archive test"
HANDOFF = {"HTTP_X_PKUBA_ARCHIVE_DELIVERY": "caddy"}


@pytest.fixture
def download(settings, tmp_path, client):
    settings.ARCHIVE_ROOT = tmp_path
    actor = Account.objects.create(username="download-test", role=Account.Role.SUPERADMIN)
    client.force_login(actor)
    job_id = uuid4()
    name = "PKUBA_FullBackup_测试.tar.zst"
    key = f"jobs/{job_id}/{name}"
    path = tmp_path / key
    path.parent.mkdir(parents=True)
    path.write_bytes(CONTENT)
    job = ArchiveJob.objects.create(
        id=job_id, kind=ArchiveJob.Kind.SYSTEM_RAW, requested_by=actor,
        status=ArchiveJob.Status.READY, filename=name, artifact_key=key, byte_size=len(CONTENT),
        file_sha256=hashlib.sha256(CONTENT).hexdigest(),
        expires_at=timezone.now() + timedelta(hours=24),
    )
    result = client.post(f"/api/v1/admin/archive-jobs/{job.id}/download-ticket", secure=True)
    assert result.status_code == 200 and result.json()["expires_in"] == 900
    return job, path, result.json()["url"]


def test_handoff_issues_fixed_grant_only_after_valid_start(client, download, monkeypatch):
    job, _, url = download
    start = time.time()
    invalid = client.get(url, secure=True, HTTP_RANGE="bytes=300-", **HANDOFF)
    assert invalid.status_code == 416 and not invalid.cookies
    response = client.get(url, secure=True, **HANDOFF)
    assert response.status_code == 200 and response.content == b""
    assert response["X-PKUBA-Archive-Path"] == "/" + quote(job.artifact_key)
    assert response["ETag"] == f'"{job.file_sha256}"'
    assert response["Cache-Control"] == "no-store, private"
    assert response["Accept-Ranges"] == "bytes"
    (cookie,) = response.cookies.values()
    assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Strict"
    assert cookie["path"] == urlsplit(url).path and cookie["max-age"] == 21600
    headers = {"HTTP_RANGE": "bytes=6-", "HTTP_IF_RANGE": response["ETag"]}
    for seconds in (60, 3600, 21595):
        monkeypatch.setattr(time, "time", lambda seconds=seconds: start + seconds)
        partial = client.get(url, secure=True, **headers)
        assert partial.status_code == 206 and not partial.cookies
        assert b"".join(partial.streaming_content) == CONTENT[6:]
    monkeypatch.setattr(time, "time", lambda: start + 21605)
    assert client.get(url, secure=True, **headers).status_code == 401


@pytest.mark.parametrize("delivery", [{}, HANDOFF])
def test_conditional_request_without_content_does_not_start_a_download(
    client, download, delivery, monkeypatch,
):
    job, _, url = download
    etag = f'"{job.file_sha256}"'
    for condition, expected in (
        ({"HTTP_IF_NONE_MATCH": etag}, 304),
        ({"HTTP_IF_MATCH": '"different"'}, 412),
        ({"HTTP_IF_MODIFIED_SINCE": "Fri, 01 Jan 2100 00:00:00 GMT"}, 304),
        ({"HTTP_IF_UNMODIFIED_SINCE": "Sat, 01 Jan 2000 00:00:00 GMT"}, 412),
    ):
        response = client.get(url, secure=True, **delivery, **condition)
        assert response.status_code == expected and not response.cookies
        assert not response.has_header("X-PKUBA-Archive-Path")
        assert response["ETag"] == etag and response["Cache-Control"] == "no-store, private"
    job.refresh_from_db()
    assert job.download_count == 0 and job.last_downloaded_at is None
    later = time.time() + 3600
    monkeypatch.setattr(time, "time", lambda: later)
    assert client.get(url, secure=True, HTTP_RANGE="bytes=1-", **delivery).status_code == 401


def test_expired_url_cannot_start_or_switch_transfers(client, download, monkeypatch):
    job, _, url = download
    issued = time.time()
    monkeypatch.setattr(time, "time", lambda: issued + 901)
    assert client.get(url, secure=True, HTTP_RANGE="bytes=1-").status_code == 401
    monkeypatch.setattr(time, "time", lambda: issued + 1)
    first = client.get(url, secure=True, **HANDOFF)
    (name,) = first.cookies
    monkeypatch.setattr(time, "time", lambda: issued + 3600)
    for headers in (
        {}, {"HTTP_RANGE": "bytes=0-"}, {"HTTP_RANGE": "bytes=-3"},
        {"HTTP_RANGE": "bytes=5-", "HTTP_IF_RANGE": '"other"'},
    ):
        failed = client.get(url, secure=True, **headers, **HANDOFF)
        assert failed.status_code == 401 and not failed.has_header("X-PKUBA-Archive-Path")
    other = Client()
    other.force_login(job.requested_by)
    other.cookies[name] = first.cookies[name].value
    assert other.get(url, secure=True, HTTP_RANGE="bytes=5-").status_code == 401
    client.cookies[name] = first.cookies[name].value + "x"
    assert client.get(url, secure=True, HTTP_RANGE="bytes=5-").status_code == 401
    job.refresh_from_db()
    assert job.download_count == 1


def test_resume_rechecks_current_file_and_permissions(client, download, monkeypatch):
    job, path, url = download
    assert client.get(url, secure=True, **HANDOFF).status_code == 200
    later = time.time() + 3600
    monkeypatch.setattr(time, "time", lambda: later)

    def rejected(status):
        result = client.get(url, secure=True, HTTP_RANGE="bytes=3-", **HANDOFF)
        assert result.status_code == status
        assert not result.has_header("X-PKUBA-Archive-Path")

    jobs = ArchiveJob.objects.filter(id=job.id)
    jobs.update(file_sha256="0" * 64)
    rejected(401)
    jobs.update(file_sha256=job.file_sha256, expires_at=timezone.now())
    rejected(409)
    jobs.update(expires_at=job.expires_at, status=ArchiveJob.Status.DISCARDED)
    rejected(409)
    jobs.update(status=ArchiveJob.Status.READY)
    path.write_bytes(b"truncated")
    rejected(404)
    path.unlink()
    rejected(404)
    path.write_bytes(CONTENT)
    Account.objects.filter(pk=job.requested_by_id).update(role=Account.Role.ADMIN)
    rejected(401)
    client.logout()
    rejected(401)


def test_only_the_jobs_own_final_file_is_eligible(client, download, tmp_path):
    job, path, url = download
    jobs = ArchiveJob.objects.filter(id=job.id)
    for name, key in (
        (job.filename, f"jobs/{uuid4()}/{job.filename}"),
        ("../other.zip", f"jobs/{job.id}/../other.zip"),
        ("file.partial", f"jobs/{job.id}/file.partial"),
        (job.filename, str(path)),
    ):
        jobs.update(filename=name, artifact_key=key)
        assert client.get(url, secure=True, **HANDOFF).status_code == 404
    jobs.update(filename=job.filename, artifact_key=job.artifact_key)
    target = tmp_path / "other.zip"
    path.rename(target)
    path.symlink_to(target)
    assert client.get(url, secure=True, **HANDOFF).status_code == 404
    job.refresh_from_db()
    assert job.download_count == 0


def test_direct_api_if_range_and_invalid_ranges(client, download):
    job, _, url = download
    result = client.get(url, secure=True, HTTP_RANGE="bytes=3-", HTTP_IF_RANGE='"old"')
    assert result.status_code == 200 and result["ETag"] == f'"{job.file_sha256}"'
    assert b"".join(result.streaming_content) == CONTENT
    for value in ("bytes=-0", "bytes=3-1", "bytes=0-2,4-6", "bytes=" + "9" * 4500 + "-"):
        assert client.get(url, secure=True, HTTP_RANGE=value).status_code == 416
