"""Content-addressed research artifacts. Never pickle executable objects."""

import gzip
import hashlib
import json
import os
import re
from pathlib import Path


class ArtifactStore:
    def __init__(self):
        self.bucket = os.environ.get("MTF_PATTERNS_BUCKET")
        self.root = os.environ.get("MTF_PATTERNS_LOCAL_ARTIFACT_DIR")
        self.max_bytes = int(
            os.environ.get("MTF_PATTERNS_MAX_ARTIFACT_BYTES", "33554432")
        )
        if not self.bucket and not self.root:
            raise ValueError("ARTIFACT_STORAGE_NOT_CONFIGURED")
        if self.bucket:
            import boto3
            from botocore.config import Config

            self.client = boto3.client(
                "s3",
                endpoint_url=os.environ.get("MTF_PATTERNS_S3_ENDPOINT"),
                config=Config(
                    connect_timeout=5, read_timeout=15, retries={"max_attempts": 2}
                ),
            )

    def put(self, value):
        raw = json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(raw) > self.max_bytes:
            raise ValueError("ARTIFACT_BUDGET_EXCEEDED")
        key = hashlib.sha256(raw).hexdigest()
        body = gzip.compress(raw)
        if self.bucket:
            self.client.put_object(
                Bucket=self.bucket,
                Key="mtf-patterns/" + key + ".json.gz",
                Body=body,
                ContentType="application/gzip",
            )
        else:
            directory = Path(self.root)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (key + ".json.gz")
            if not path.exists():
                import tempfile

                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
                    f.write(body)
                    temp = f.name
                os.replace(temp, path)
        return key

    def get(self, key):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("INVALID_ARTIFACT_REFERENCE")
        if self.bucket:
            stream = self.client.get_object(
                Bucket=self.bucket, Key="mtf-patterns/" + key + ".json.gz"
            )["Body"]
            try:
                body = stream.read(self.max_bytes + 1)
            finally:
                stream.close()
        else:
            body = (Path(self.root) / (key + ".json.gz")).read_bytes()
        if len(body) > self.max_bytes:
            raise ValueError("ARTIFACT_BUDGET_EXCEEDED")
        import io

        with gzip.GzipFile(fileobj=io.BytesIO(body)) as zipped:
            raw = zipped.read(self.max_bytes + 1)
        if len(raw) > self.max_bytes or hashlib.sha256(raw).hexdigest() != key:
            raise ValueError("ARTIFACT_INTEGRITY_ERROR")
        return json.loads(raw)
