"""Synthetic object generations only. No cloud SDK or network required."""

import base64
import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from app.services import provider_archive_recovery as recovery
from app.services.document_storage import DocumentStorageError, local_generation

DATA = b"synthetic encrypted bytes" * 4
DIGEST = hashlib.sha256(DATA).hexdigest()
PAST = datetime.now(timezone.utc) - timedelta(days=1)
FUTURE = PAST + timedelta(days=2)


def record(version="version-1"):
    return Obj(
        response_payload={"state": "stored", "version": version, "etag": "etag"},
        request_hash=DIGEST,
    )


@pytest.mark.parametrize("change", ["none", "replace", "modify", "linked"])
def test_windows_handle_closed_and_identity_rechecked(tmp_path, monkeypatch, change):
    path = tmp_path / "object"
    path.write_bytes(DATA)
    # Match the real write receipt, which captures the open handle.
    with path.open("rb") as handle:
        row = record(local_generation(os.fstat(handle.fileno())))
    storage = Obj(root=tmp_path, _path=lambda key: tmp_path / key)
    opened = []
    original_open, unlink = Path.open, Path.unlink

    class Tracked:
        def __enter__(self):
            handle = original_open(path, "rb")
            opened.append(handle)
            return handle

        def __exit__(self, *args):
            opened[-1].close()
            if change == "replace":
                replacement = tmp_path / "other"
                replacement.write_bytes(DATA)
                replacement.replace(path)
            elif change == "modify":
                path.write_bytes(b"different")
            elif change == "linked":
                (tmp_path / "other").hardlink_to(path)

    def windows_unlink(self):
        if not opened or not all(handle.closed for handle in opened):
            raise PermissionError(32, "synthetic sharing violation")
        unlink(self)

    monkeypatch.setattr(
        Path,
        "open",
        lambda self, mode: Tracked() if mode == "rb" else original_open(self, mode),
    )
    monkeypatch.setattr(Path, "unlink", windows_unlink)
    if change == "none":
        assert recovery._local_generation(storage, path.name, row, remove=True)
        assert not path.exists()
    else:
        with pytest.raises(DocumentStorageError):
            recovery._local_generation(storage, path.name, row, remove=True)
        assert path.exists()


@pytest.mark.parametrize(
    "scenario",
    [
        "expired",
        "held",
        "unknown_hold",
        "incomplete",
        "unknown",
        "denied",
        "naive",
        "changed",
        "future",
        "lost_ack",
        "wrong_ack",
        "late_hold",
        "ambiguous_policy",
        "malformed_version",
    ],
)
def test_s3_pinned_retention_and_lost_ack(scenario):
    client = Mock()
    storage = Obj(client=client, bucket="synthetic")
    location = dict(Bucket="synthetic", Key="object", VersionId="version-1")
    head = dict(
        VersionId="version-1",
        ETag="etag",
        ServerSideEncryption="aws:kms",
        ChecksumSHA256=base64.b64encode(bytes.fromhex(DIGEST)).decode(),
        ObjectLockLegalHoldStatus="OFF",
    )
    expiry = {"naive": PAST.replace(tzinfo=None), "future": FUTURE}.get(scenario, PAST)
    response = {"Retention": {"Mode": "COMPLIANCE", "RetainUntilDate": expiry}}
    if scenario == "held":
        head["ObjectLockLegalHoldStatus"] = "ON"
    elif scenario == "unknown_hold":
        del head["ObjectLockLegalHoldStatus"]
    elif scenario == "incomplete":
        del response["Retention"]["RetainUntilDate"]
    elif scenario == "unknown":
        response = {}
    elif scenario == "ambiguous_policy":
        response["Retention"]["UnknownHold"] = True
    elif scenario == "malformed_version":
        head["VersionId"] = "version\x00other"
    elif scenario == "denied":
        client.get_object_retention.side_effect = PermissionError()
    client.get_object_retention.return_value = response
    pinned = head.copy()
    if scenario == "changed":
        pinned["ChecksumSHA256"] = "wrong"
    if scenario == "late_hold":
        pinned["ObjectLockLegalHoldStatus"] = "ON"
    client.head_object.side_effect = [head, pinned]
    client.delete_object.return_value = {
        "VersionId": "other" if scenario == "wrong_ack" else "version-1"
    }
    if scenario == "lost_ack":
        client.delete_object.side_effect = TimeoutError()

    def remove():
        row = record(head["VersionId"]) if scenario == "malformed_version" else record()
        return recovery._s3_generation(storage, "object", row, remove=True)

    if scenario == "expired":
        assert remove() == ("version-1", "etag")
        client.get_object_retention.assert_called_once_with(**location)
    else:
        with pytest.raises((DocumentStorageError, TimeoutError, PermissionError)):
            remove()
    if scenario in ("expired", "lost_ack", "wrong_ack"):
        client.delete_object.assert_called_once_with(**location)
        missing = ClientError({"Error": {"Code": "404"}}, "HeadObject")
        client.head_object.side_effect = [missing, missing]
        assert remove() is False
        client.head_object.assert_called_with(**location)
        assert client.delete_object.call_count == 1
    else:
        client.delete_object.assert_not_called()


class Missing(Exception):
    error_code = "BlobNotFound"


@pytest.mark.parametrize(
    "scenario",
    [
        "expired",
        "clear",
        "active",
        "held",
        "unknown_hold",
        "unknown_policy",
        "naive",
        "changed",
        "etag",
        "tampered",
        "hidden",
        "lost_ack",
        "late_hold",
        "missing_container",
        "no_version",
        "still_present",
    ],
)
def test_azure_conditional_version_only(monkeypatch, scenario):
    blob = Mock()
    storage = Obj(
        _with_blob=lambda key, fn, *, recovery: fn(blob) if recovery else None,
        _not_found=Missing,
    )
    sdk = Obj(MatchConditions=Obj(IfNotModified="match"))
    monkeypatch.setattr(recovery, "import_module", lambda name: sdk)
    expiry = {"active": FUTURE, "naive": PAST.replace(tzinfo=None), "clear": None}.get(
        scenario, PAST
    )
    props = Obj(
        version_id="new" if scenario == "changed" else "version-1",
        etag="other" if scenario == "etag" else "etag",
        has_legal_hold=None if scenario == "unknown_hold" else scenario == "held",
        immutability_policy=None
        if scenario == "unknown_policy"
        else Obj(expiry_time=expiry, policy_mode="Locked" if expiry else None),
    )
    blob.get_blob_properties.return_value = props
    blob.download_blob.return_value.readall.return_value = (
        DATA if scenario != "tampered" else DATA[::-1]
    )
    if scenario in ("expired", "clear"):
        blob.get_blob_properties.side_effect = [props, props, Missing()]
    if scenario == "hidden":
        blob.get_blob_properties.side_effect = [Missing(), props]
    if scenario == "missing_container":
        error = Missing()
        error.error_code = "ContainerNotFound"
        blob.get_blob_properties.side_effect = error
    if scenario == "lost_ack":
        blob.delete_blob.side_effect = TimeoutError()
    if scenario == "late_hold":
        blob.get_blob_properties.side_effect = [
            props,
            Obj(**{**vars(props), "has_legal_hold": True}),
        ]

    def remove():
        row = record(None) if scenario == "no_version" else record()
        return recovery._azure_generation(storage, "object", row, remove=True)

    if scenario in ("expired", "clear"):
        assert remove() == ("version-1", "etag")
    else:
        with pytest.raises((DocumentStorageError, TimeoutError, Missing)):
            remove()
    if scenario == "still_present":
        assert blob.delete_blob.call_count == 1
        return
    if scenario in ("expired", "clear", "lost_ack"):
        expected = dict(
            version_id="version-1",
            etag="etag",
            match_condition="match",
            logging_enable=False,
        )
        blob.download_blob.assert_called_once_with(
            offset=0, length=recovery._MAX_CIPHERTEXT + 1, **expected
        )
        blob.delete_blob.assert_called_once_with(**expected)
        blob.get_blob_properties.side_effect = [Missing(), Missing()]
        assert remove() is False
        blob.get_blob_properties.assert_called_with(
            version_id="version-1", logging_enable=False
        )
        assert blob.delete_blob.call_count == 1
    else:
        blob.delete_blob.assert_not_called()


@pytest.mark.asyncio
async def test_unversioned_provider_delete_is_denied_even_for_matching_owner():
    tenant = "00000000-0000-4000-8000-000000000001"
    patient = "00000000-0000-4000-8000-000000000002"
    key = f"{tenant}/{patient}/{'a'*32}.bin"
    s3 = object.__new__(recovery.S3EncryptedDocumentStorage)
    s3.bucket = "synthetic"
    s3.client = Mock()
    azure = object.__new__(recovery.AzureEncryptedDocumentStorage)
    azure._prefix = "azure+encrypted://synthetic/synthetic/"
    azure._with_blob = Mock()
    for storage, prefix in ((s3, "s3://synthetic/"), (azure, azure._prefix)):
        with pytest.raises(DocumentStorageError, match="archive recovery"):
            await storage.delete_document(
                prefix + key, tenant_id=tenant, patient_id=patient
            )
    s3.client.delete_object.assert_not_called()
    azure._with_blob.assert_not_called()


def test_real_s3_sdk_sends_only_the_pinned_delete(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    import boto3
    from botocore import UNSIGNED
    from botocore.awsrequest import AWSResponse
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url="https://synthetic.invalid",
        region_name="ap-south-1",
        config=Config(signature_version=UNSIGNED, retries={"max_attempts": 0}),
    )
    sent = []

    def respond(request):
        query = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
        sent.append((request.method, query))
        assert "x-amz-bypass-governance-retention" not in request.headers
        body = b""
        status = 200
        headers = {"x-amz-version-id": "version-1"}
        if request.method == "HEAD":
            headers.update(
                {
                    "ETag": "etag",
                    "x-amz-server-side-encryption": "aws:kms",
                    "x-amz-checksum-sha256": base64.b64encode(
                        bytes.fromhex(DIGEST)
                    ).decode(),
                    "x-amz-object-lock-legal-hold": "OFF",
                }
            )
        elif request.method == "GET":
            assert "retention" in query
            body = b'<Retention xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Mode>COMPLIANCE</Mode><RetainUntilDate>2001-01-01T00:00:00Z</RetainUntilDate></Retention>'
        else:
            assert request.method == "DELETE"
            status = 204
        return AWSResponse(request.url, status, headers, Obj(stream=lambda: [body]))

    monkeypatch.setattr(client._endpoint.http_session, "send", respond)
    storage = Obj(client=client, bucket="synthetic")
    assert recovery._s3_generation(storage, "object", record(), remove=True) == (
        "version-1",
        "etag",
    )
    assert [method for method, _ in sent] == ["HEAD", "HEAD", "GET", "DELETE"]
    for _, query in sent[1:]:
        assert query["versionId"] == ["version-1"]
    assert sent[-1][1] == {"versionId": ["version-1"]}


@pytest.mark.parametrize(
    "hold,policy", [(None, False), (True, False), (False, True), (False, None)]
)
def test_container_hold_or_unknown_blocks_azure_before_blob_access(hold, policy):
    from contextlib import nullcontext

    storage = object.__new__(recovery.AzureEncryptedDocumentStorage)
    storage.account = "synthetic"
    storage.container = "synthetic"
    storage.client_id = None
    storage._prefix = "synthetic"
    storage._identity_type = lambda: nullcontext(None)
    container = Mock()
    container.get_container_properties.return_value = Obj(
        public_access=None, has_legal_hold=hold, has_immutability_policy=policy
    )
    storage._container_type = lambda **kwargs: nullcontext(container)
    with pytest.raises(DocumentStorageError, match="retention uncertain"):
        recovery._azure_generation(storage, "object", record(), remove=True)
    container.get_blob_client.assert_not_called()


def test_missing_parent_is_not_a_delete_acknowledgement(tmp_path):
    storage = Obj(root=tmp_path, _path=lambda key: tmp_path / key)
    with pytest.raises(DocumentStorageError, match="directory unavailable"):
        recovery._local_generation(storage, "unmounted/object", record(), remove=True)
    (tmp_path / "unmounted").mkdir()
    assert (
        recovery._local_generation(storage, "unmounted/object", record(), remove=True)
        is False
    )
