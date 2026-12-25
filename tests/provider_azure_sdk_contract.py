"""Run explicitly with the optional pinned Azure SDK. Transport is fully synthetic."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from azure.core.exceptions import ResourceNotFoundError
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.storage.blob import BlobClient
from requests.structures import CaseInsensitiveDict

from app.services.provider_archive_recovery import _azure_generation
from tests.test_provider_retention import DATA, record


class Reply(HttpResponse):
    def __init__(self, request, status, headers):
        super().__init__(request, None)
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers)
        self.reason = "synthetic"

    def body(self):
        return DATA if self.status_code == 206 else b""

    def stream_download(self, pipeline, **kwargs):
        class Stream:
            response = self
            content_length = len(DATA)

            def __iter__(self):
                yield self.response.body()

        return Stream()


class Offline(HttpTransport):
    def __init__(self):
        self.sent = []

    def open(self):
        pass

    def close(self):
        pass

    def __exit__(self, *args):
        self.close()

    def send(self, request, **kwargs):
        query = parse_qs(urlsplit(request.url).query)
        self.sent.append((request.method, query, request.headers.get("If-Match")))
        headers = {
            "ETag": '"tag"',
            "x-ms-version-id": "version-1",
            "x-ms-legal-hold": "false",
            "Content-Length": str(len(DATA)),
            "x-ms-immutability-policy-until-date": "Mon, 01 Jan 2001 00:00:00 GMT",
            "x-ms-immutability-policy-mode": "Locked",
            "x-ms-blob-type": "BlockBlob",
        }
        if request.method == "GET":
            headers["Content-Range"] = f"bytes 0-{len(DATA)-1}/{len(DATA)}"
            return Reply(request, 206, headers)
        if request.method == "DELETE":
            return Reply(request, 202, {})
        if len(self.sent) > 4:
            return Reply(request, 404, {"x-ms-error-code": "BlobNotFound"})
        return Reply(request, 200, headers)


def test_real_azure_sdk_sends_only_conditional_versioned_delete():
    transport = Offline()
    with BlobClient(
        "https://synthetic.invalid",
        "container",
        "object",
        transport=transport,
        retry_total=0,
    ) as blob:
        storage = SimpleNamespace(
            _with_blob=lambda key, operation, *, recovery: operation(blob)
            if recovery
            else None,
            _not_found=ResourceNotFoundError,
        )
        row = record()
        row.response_payload["etag"] = '"tag"'
        assert _azure_generation(storage, "object", row, remove=True) == (
            "version-1",
            '"tag"',
        )
    pinned = {"versionid": ["version-1"]}
    assert transport.sent == [
        ("HEAD", {}, None),
        ("GET", pinned, '"tag"'),
        ("HEAD", pinned, None),
        ("DELETE", pinned, '"tag"'),
        ("HEAD", pinned, None),
    ]
