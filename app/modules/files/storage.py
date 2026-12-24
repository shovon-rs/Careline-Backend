"""Private file storage. Files are only reachable through short-lived signed links."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from pathlib import Path
from urllib.parse import quote, urlencode

from app.core.config import Settings


class LocalStorage:
    """Development storage on disk. Links point at the API's /v1/files/raw route."""

    def __init__(self, settings: Settings, api_base: str = ""):
        self._root = Path(settings.local_storage_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._secret = settings.file_signing_secret.encode()
        self._ttl = settings.file_url_ttl_seconds
        self._api_base = api_base

    def _path(self, key: str) -> Path:
        path = (self._root / key).resolve()
        if self._root not in path.parents:
            raise ValueError("bad storage key")
        return path

    async def put(self, key: str, data: bytes, mime: str) -> None:
        path = self._path(key)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, data)

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._path(key).read_bytes)

    def _sig(self, key: str, exp: int) -> str:
        return hmac.new(self._secret, f"{key}:{exp}".encode(), hashlib.sha256).hexdigest()

    async def signed_url(self, key: str, filename: str) -> str:
        exp = int(time.time()) + self._ttl
        query = urlencode({"exp": exp, "sig": self._sig(key, exp), "name": filename})
        return f"{self._api_base}/v1/files/raw/{quote(key)}?{query}"

    def check(self, key: str, exp: int, sig: str) -> bool:
        return exp >= time.time() and hmac.compare_digest(self._sig(key, exp), sig)


class S3Storage:
    def __init__(self, settings: Settings):
        import boto3

        self._bucket = settings.s3_bucket
        self._ttl = settings.file_url_ttl_seconds
        self._s3 = boto3.client("s3", region_name=settings.s3_region)

    async def put(self, key: str, data: bytes, mime: str) -> None:
        await asyncio.to_thread(
            self._s3.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=mime,
            ServerSideEncryption="aws:kms",
        )

    async def get(self, key: str) -> bytes:
        obj = await asyncio.to_thread(self._s3.get_object, Bucket=self._bucket, Key=key)
        return await asyncio.to_thread(obj["Body"].read)

    async def signed_url(self, key: str, filename: str) -> str:
        return await asyncio.to_thread(
            self._s3.generate_presigned_url,
            "get_object",
            Params={
                "Bucket": self._bucket,
                "Key": key,
                "ResponseContentDisposition": f'attachment; filename="{filename}"',
            },
            ExpiresIn=self._ttl,
        )


def make_storage(settings: Settings):
    if settings.storage_backend == "s3":
        return S3Storage(settings)
    return LocalStorage(settings, api_base=settings.public_api_url.rstrip("/"))
