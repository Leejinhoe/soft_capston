"""Private R2 storage for newly generated story media."""
import asyncio
import hashlib
import os
import re

from bson import ObjectId


def enabled():
    return os.getenv("R2_MEDIA_ENABLED", "").strip().lower() == "true"


def _client():
    import boto3

    account = os.environ["CLOUDFLARE_ACCOUNT_ID"].strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", account):
        raise ValueError("Invalid R2 account ID")
    return boto3.client(
        "s3", endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        region_name="auto",
    )


def _bucket():
    bucket = os.environ["R2_BUCKET"].strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,62}", bucket):
        raise ValueError("Invalid R2 bucket")
    return bucket


def object_key(story_id, kind, media_id):
    if not ObjectId.is_valid(str(media_id)) or kind not in ("image", "video", "journey"):
        raise ValueError("Invalid media identifier")
    if story_id:
        if not ObjectId.is_valid(str(story_id)):
            raise ValueError("Invalid story identifier")
        return f"stories/{story_id}/{kind}/{media_id}"
    return f"unattached/{kind}/{media_id}"


def legacy_media_object_key(media_id):
    """Return the key used by character assets migrated before the R2 index existed."""
    if not ObjectId.is_valid(str(media_id)):
        raise ValueError("Invalid legacy media identifier")
    return f"media/{media_id}"


def _read_object(client, key, limit):
    obj = client.get_object(Bucket=_bucket(), Key=key)
    if obj["ContentLength"] > limit:
        obj["Body"].close()
        raise ValueError("R2 media exceeds read limit")
    try:
        data = obj["Body"].read(limit + 1)
    finally:
        obj["Body"].close()
    if len(data) > limit:
        raise ValueError("R2 media exceeds read limit")
    digest = obj.get("Metadata", {}).get("sha256")
    if digest and hashlib.sha256(data).hexdigest() != digest:
        raise IOError("R2 media checksum mismatch")
    return data


def _put(key, content, content_type):
    digest = hashlib.sha256(content).hexdigest()
    client = _client()
    client.put_object(Bucket=_bucket(), Key=key, Body=content,
                      ContentType=content_type, Metadata={"sha256": digest})
    try:
        if hashlib.sha256(_read_object(client, key, len(content))).hexdigest() != digest:
            raise IOError("R2 upload verification failed")
    except Exception:
        try:
            client.delete_object(Bucket=_bucket(), Key=key)
        except Exception:
            pass
        raise
    return digest


async def put(key, content, content_type):
    return await asyncio.to_thread(_put, key, content, content_type)


async def get(key, limit):
    return await asyncio.to_thread(lambda: _read_object(_client(), key, limit))


async def delete(key):
    return await asyncio.to_thread(lambda: _client().delete_object(Bucket=_bucket(), Key=key))


async def exists(key):
    from botocore.exceptions import ClientError
    try:
        await asyncio.to_thread(lambda: _client().head_object(Bucket=_bucket(), Key=key))
        return True
    except ClientError as error:
        if str(error.response.get("Error", {}).get("Code")) in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
