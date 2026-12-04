"""List a source's documents with their versions, in one pass over the bucket.

The text stage needs three things from the bucket: which documents exist and at what
version, which of them have a label, and how many files it cannot read. All three come
from one listing, so no object is read to find out whether it exists.
"""

from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from dia.extractors import content_type_for
from dia.pipeline_ledger import document_version
from dia.sources.sidecar import is_document_key, is_sidecar_key, sidecar_key

NO_EXTENSION = "(none)"


@dataclass(frozen=True)
class DocumentListing:
    """What a bucket prefix holds.

    Attributes:
        versions: Each document an extractor can read, by key, with its version (from
            `document_version`), in the order S3 listed them.
        labelled: The keys in `versions` that have a label next to them.
        unsupported: How many files no extractor reads, by lowercase extension (`.pptx`).
            Labels and other `.json` files are not counted.
    """

    versions: dict[str, str] = field(default_factory=dict)
    labelled: frozenset[str] = frozenset()
    unsupported: Counter[str] = field(default_factory=Counter)


def list_documents(s3_client: Any, bucket: str, prefix: str) -> DocumentListing:
    """List the documents under `prefix`, following S3's pages of at most 1000 keys.

    Args:
        s3_client: A boto3 S3 client that can list the bucket.
        bucket: The bucket name.
        prefix: Only keys under this prefix are listed, for example `files/`.

    Returns:
        The documents to read, which of them have a label, and a count of the files
        that cannot be read.

    Raises:
        botocore.exceptions.ClientError: If the bucket cannot be listed.
    """
    versions: dict[str, str] = {}
    label_keys: set[str] = set()
    unsupported: Counter[str] = Counter()

    for page in s3_client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key: str = item["Key"]
            if key.endswith("/"):
                continue
            if is_sidecar_key(key):
                label_keys.add(key)
            elif not is_document_key(key):
                continue
            elif content_type_for(key) is None:
                unsupported[PurePosixPath(key).suffix.lower() or NO_EXTENSION] += 1
            else:
                versions[key] = document_version(item["LastModified"])

    labelled = frozenset(key for key in versions if sidecar_key(key) in label_keys)
    return DocumentListing(versions=versions, labelled=labelled, unsupported=unsupported)
