from pathlib import Path
from urllib.parse import unquote, urlparse

from botocore.exceptions import BotoCoreError, ClientError
from botocore.exceptions import ConnectionError as EndpointError

from fione.config import Settings
from fione.storage.base import Storage
from fione.storage.local import LocalStorage
from fione.storage.s3 import S3Storage

__all__ = [
    "LocalStorage",
    "S3Storage",
    "Storage",
    "StorageSetupError",
    "open_storage",
    "prepare_storage",
]

_CREDENTIALS_REFUSED = {"403", "AccessDenied", "SignatureDoesNotMatch", "InvalidAccessKeyId"}


class StorageSetupError(Exception):
    """The S3 bucket could not be prepared; the message names the settings to check."""


def open_storage(settings: Settings) -> Storage:
    """Pick the backend from the ``storage_url`` scheme.

    ``file:///abs/dir`` -> ``LocalStorage``. ``s3://bucket[/key/prefix]`` -> ``S3Storage``
    using the endpoint, credentials and region from ``settings``; the bucket must
    already exist (see ``S3Storage.ensure_bucket``).
    """
    url = urlparse(settings.storage_url)
    if url.scheme == "file":
        if url.netloc:
            raise ValueError(
                f"file storage_url must be file:///absolute/path: {settings.storage_url}"
            )
        return LocalStorage(Path(unquote(url.path)))
    if url.scheme == "s3":
        if not url.netloc:
            raise ValueError(f"s3 storage_url needs a bucket: {settings.storage_url}")
        return S3Storage(
            bucket=url.netloc,
            key_prefix=unquote(url.path),
            endpoint=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            region=settings.s3_region,
        )
    raise ValueError(f"unsupported storage_url: {settings.storage_url}")


def prepare_storage(settings: Settings) -> None:
    """Open the storage and, on S3, create the bucket when it does not exist yet.

    Raises ``StorageSetupError`` when the S3 server refuses or cannot be reached. Its
    message names the bucket, the endpoint, the failure and the settings to check; it
    never includes the access or secret key.
    """
    storage = open_storage(settings)
    if not isinstance(storage, S3Storage):
        return
    try:
        storage.ensure_bucket()
    except (ClientError, BotoCoreError) as e:
        endpoint = settings.s3_endpoint or "the default AWS endpoint"
        where = f"Cannot use the S3 bucket '{storage.bucket}' at {endpoint}"
        if isinstance(e, ClientError):
            code = str(e.response.get("Error", {}).get("Code", ""))
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            failure = f"the server answered HTTP {status}" + (
                f" {code}" if code and code != str(status) else ""
            )
            if status == 403 or code in _CREDENTIALS_REFUSED:
                hint = (
                    "Check FIONE_S3_ACCESS_KEY / FIONE_S3_SECRET_KEY, and that this key "
                    "may use the bucket named in FIONE_STORAGE_URL."
                )
            else:
                hint = "Check FIONE_STORAGE_URL, FIONE_S3_ENDPOINT and FIONE_S3_REGION."
        elif isinstance(e, EndpointError):
            failure = f"could not reach the endpoint ({e})"
            hint = "Check FIONE_S3_ENDPOINT and that the S3 server is reachable from here."
        else:
            failure = str(e)
            hint = (
                "Check FIONE_STORAGE_URL, FIONE_S3_ENDPOINT, "
                "FIONE_S3_ACCESS_KEY / FIONE_S3_SECRET_KEY and FIONE_S3_REGION."
            )
        raise StorageSetupError(f"{where}: {failure}. {hint}") from None
