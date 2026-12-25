"""Exercise the native encrypted archive path without substituting file operations."""

import base64
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import DocumentStorageConfig
from app.services.document_storage import (
    DocumentStorageError,
    LocalEncryptedDocumentStorage,
)
from app.services.provider_archive_recovery import _local_generation


def test_windows_entry_matches_creation_time_and_identity(monkeypatch):
    from app.services import provider_archive_recovery as recovery

    monkeypatch.setattr(recovery, "os", SimpleNamespace(name="nt", path=os.path))
    handle = SimpleNamespace(st_dev=1, st_ino=2, st_ctime_ns=100, st_birthtime_ns=80)
    entry = SimpleNamespace(st_dev=1, st_ino=2, st_ctime_ns=80, st_birthtime_ns=80)
    assert recovery._same_local_entry(handle, entry)
    entry.st_birthtime_ns = 81
    assert not recovery._same_local_entry(handle, entry)
    entry.st_birthtime_ns = 80
    entry.st_ino = 3
    assert not recovery._same_local_entry(handle, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_native_rollback_cleanup_keeps_other_generations(tmp_path, changed):
    storage = LocalEncryptedDocumentStorage(
        DocumentStorageConfig(
            provider="local",
            environment="test",
            local_root=tmp_path,
            encryption_key=base64.urlsafe_b64encode(os.urandom(32)).decode(),
        )
    )
    scope = dict(
        tenant_id=str(uuid4()), patient_id=str(uuid4()), mime_type="application/pdf"
    )
    digests = {}

    async def reserve(key, digest):
        digests[key] = digest

    existing = await storage.put_document(b"accepted", reserve=reserve, **scope)
    candidate = await storage.put_document(b"uncommitted", reserve=reserve, **scope)
    old = storage._path(existing.object_key)
    preserved = old.read_bytes()
    key = candidate.object_key
    path = storage._path(key)
    row = SimpleNamespace(
        request_hash=digests[key],
        response_payload={"state": "stored", "version": candidate.version_id},
    )
    assert _local_generation(storage, key, row, remove=False)
    assert path.exists()
    if changed:
        # Replace the directory entry with identical ciphertext and a new file ID.
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        with pytest.raises(DocumentStorageError):
            _local_generation(storage, key, row, remove=True)
        assert path.exists()
    else:
        assert _local_generation(storage, key, row, remove=True)
        assert not path.exists()
        assert _local_generation(storage, key, row, remove=True) is False
    assert old.read_bytes() == preserved
