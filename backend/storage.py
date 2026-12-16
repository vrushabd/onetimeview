import os
import uuid
import logging
import traceback
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError
from botocore.config import Config
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True), override=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SERVER_CONFIGS = {
    "b2_1": {
        "label": "Server 1",
        "endpoint_env": "B2_ENDPOINT_URL",
        "key_id_env": "B2_KEY_ID",
        "app_key_env": "B2_APP_KEY",
        "bucket_env": "B2_BUCKET_NAME",
        "full_env": "B2_1_FULL",
    },
    "b2_2": {
        "label": "Server 2",
        "endpoint_env": "B2_2_ENDPOINT_URL",
        "key_id_env": "B2_2_KEY_ID",
        "app_key_env": "B2_2_APP_KEY",
        "bucket_env": "B2_2_BUCKET_NAME",
        "full_env": "B2_2_FULL",
    },
}

# In-memory cache of servers that hit a Backblaze cap/quota error, keyed by server ID -> reset UTC time
_server_full_until: dict[str, datetime] = {}


class StorageServerFullError(RuntimeError):
    """Raised when the target Backblaze B2 server is full or has reached its daily quota."""

    def __init__(self, server: str, message: str | None = None):
        self.server = server
        self.label = SERVER_CONFIGS.get(server, {}).get("label", server)
        other_server = "Server 2" if server == "b2_1" else "Server 1"
        default_msg = (
            f"{self.label} is full or has reached its daily quota. "
            f"Please select {other_server}."
        )
        super().__init__(message or default_msg)


def _normalize_server(server: str | None) -> str:
    if not server:
        return "b2_1"
    if server not in SERVER_CONFIGS:
        raise ValueError(f"Invalid storage server '{server}'. Must be one of: {', '.join(SERVER_CONFIGS)}")
    return server


def _is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def _is_quota_error(exc: Exception) -> bool:
    """Detect Backblaze B2 storage, bandwidth, or transaction cap errors."""
    msg = str(exc).lower()
    quota_keywords = (
        "cap_exceeded",
        "bandwidth_cap_exceeded",
        "transaction_cap_exceeded",
        "storage_cap_exceeded",
        "daily_limit",
        "quota",
        "limit exceeded",
        "cap exceeded",
        "insufficient storage",
    )
    if any(kw in msg for kw in quota_keywords):
        return True
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", "")).lower()
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if any(kw in code for kw in ("cap", "quota", "limit", "storage")):
            return True
        if status in (403, 507) and ("cap" in msg or "accessdenied" in code or "forbidden" in msg):
            return True
    return False


def mark_server_full(server: str):
    """Mark a server as full until next UTC midnight (when Backblaze daily caps reset)."""
    server = _normalize_server(server)
    now = datetime.now(timezone.utc)
    next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    _server_full_until[server] = next_midnight
    logger.warning(f"Marked {server} ({SERVER_CONFIGS[server]['label']}) as full until {next_midnight.isoformat()}")


def is_server_full(server: str) -> bool:
    server = _normalize_server(server)
    cfg = SERVER_CONFIGS[server]
    if _is_truthy(os.getenv(cfg["full_env"])):
        return True
    until = _server_full_until.get(server)
    if until:
        if datetime.now(timezone.utc) < until:
            return True
        _server_full_until.pop(server, None)
    return False


def is_server_configured(server: str) -> bool:
    server = _normalize_server(server)
    cfg = SERVER_CONFIGS[server]
    return all(
        bool(os.getenv(cfg[k]))
        for k in ("endpoint_env", "key_id_env", "app_key_env", "bucket_env")
    )


def get_storage_servers_status() -> list[dict]:
    """Return status metadata for all configured Backblaze B2 servers."""
    load_dotenv(find_dotenv(usecwd=True), override=True)
    result = []
    for server_id, cfg in SERVER_CONFIGS.items():
        configured = is_server_configured(server_id)
        full = is_server_full(server_id) if configured else False
        result.append({
            "id": server_id,
            "label": cfg["label"],
            "configured": configured,
            "is_full": full,
            "available": configured and not full,
        })
    return result


def _get_b2_endpoint_url(server: str = "b2_1"):
    server = _normalize_server(server)
    cfg = SERVER_CONFIGS[server]
    endpoint = os.getenv(cfg["endpoint_env"])
    if not endpoint:
        return endpoint

    endpoint = endpoint.strip()
    if "://" not in endpoint:
        endpoint = f"https://{endpoint}"

    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError(
            f"Invalid {cfg['endpoint_env']}. Use a full Backblaze S3 endpoint, "
            "for example: https://s3.us-east-005.backblazeb2.com"
        )

    return endpoint.rstrip("/")


def _require_b2_config(server: str = "b2_1"):
    server = _normalize_server(server)
    cfg = SERVER_CONFIGS[server]
    required = (cfg["endpoint_env"], cfg["key_id_env"], cfg["app_key_env"], cfg["bucket_env"])
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Backblaze {cfg['label']} is not configured. Missing: {', '.join(missing)}")
    _get_b2_endpoint_url(server)


def _get_client(server: str = "b2_1"):
    """Create and return a boto3 S3 client configured for the selected Backblaze B2 server."""
    server = _normalize_server(server)
    cfg = SERVER_CONFIGS[server]
    load_dotenv(find_dotenv(usecwd=True), override=True)
    _require_b2_config(server)
    return boto3.client(
        "s3",
        endpoint_url=_get_b2_endpoint_url(server),
        aws_access_key_id=os.getenv(cfg["key_id_env"]),
        aws_secret_access_key=os.getenv(cfg["app_key_env"]),
        config=Config(signature_version="s3v4"),
    )


def _get_bucket(server: str = "b2_1") -> str:
    server = _normalize_server(server)
    return os.getenv(SERVER_CONFIGS[server]["bucket_env"])


def upload_file(file_obj, resource_type="raw", original_filename=None, server="b2_1"):
    """
    Upload a file to the selected Backblaze B2 server.
    Verifies read/download quota is also available so broken links are not created.
    Returns a dictionary with 'public_id', 'secure_url', 'resource_type', and 'storage_server'.
    """
    server = _normalize_server(server)
    if is_server_full(server):
        raise StorageServerFullError(server)

    uploaded_key = None
    try:
        _require_b2_config(server)
        b2_endpoint = _get_b2_endpoint_url(server)
        b2_bucket = _get_bucket(server)
        logger.info(f"B2 upload ({server}) — endpoint: {b2_endpoint}, bucket: {b2_bucket}")

        if isinstance(file_obj, bytes):
            file_size = len(file_obj)
            file_obj = BytesIO(file_obj)
            file_obj.seek(0)
        else:
            pos = file_obj.tell()
            file_obj.seek(0, 2)
            file_size = file_obj.tell()
            file_obj.seek(pos)

        ext = ""
        if original_filename and "." in original_filename:
            ext = "." + original_filename.rsplit(".", 1)[-1].lower()

        file_key = f"secrets/{uuid.uuid4()}{ext}"

        import mimetypes
        content_type = "application/octet-stream"
        if original_filename:
            detected, _ = mimetypes.guess_type(original_filename)
            if detected:
                content_type = detected

        client = _get_client(server)
        client.upload_fileobj(
            file_obj,
            b2_bucket,
            file_key,
            ExtraArgs={"ContentType": content_type},
        )
        uploaded_key = file_key

        # Probe 1 byte to ensure Backblaze daily download / Class B quota is not exceeded
        # before returning a shareable link.
        if file_size > 0:
            probe_resp = client.get_object(Bucket=b2_bucket, Key=file_key, Range="bytes=0-0")
            body = probe_resp.get("Body")
            if body:
                body.close()

        logger.info(f"B2 upload successful ({server}) — key: {file_key}")
        secure_url = f"{b2_endpoint.rstrip('/')}/{b2_bucket}/{file_key}"

        return {
            "public_id": file_key,
            "secure_url": secure_url,
            "resource_type": resource_type,
            "storage_server": server,
        }

    except StorageServerFullError:
        raise
    except Exception as e:
        if _is_quota_error(e):
            if uploaded_key:
                try:
                    delete_file(uploaded_key, server=server)
                except Exception:
                    pass
            mark_server_full(server)
            raise StorageServerFullError(server) from e
        logger.error(f"B2 upload error ({server}): {str(e)}")
        logger.error(traceback.format_exc())
        raise e


def delete_file(file_key, resource_type="raw", server="b2_1"):
    """
    Permanently delete a file from the specified Backblaze B2 server by its file key.
    Deletes all object versions and delete markers so no hidden versions or (2) * marks remain.
    """
    server = _normalize_server(server)
    try:
        _require_b2_config(server)
        client = _get_client(server)
        bucket = _get_bucket(server)

        versions_to_delete = []
        try:
            paginator = client.get_paginator("list_object_versions")
            for page in paginator.paginate(Bucket=bucket, Prefix=file_key):
                for v in page.get("Versions", []):
                    if v["Key"] == file_key:
                        versions_to_delete.append({"Key": file_key, "VersionId": v["VersionId"]})
                for m in page.get("DeleteMarkers", []):
                    if m["Key"] == file_key:
                        versions_to_delete.append({"Key": file_key, "VersionId": m["VersionId"]})
        except Exception as list_err:
            logger.warning(f"Failed to list object versions for {file_key} ({server}): {list_err}")

        if versions_to_delete:
            for i in range(0, len(versions_to_delete), 1000):
                chunk = versions_to_delete[i:i + 1000]
                client.delete_objects(
                    Bucket=bucket,
                    Delete={"Objects": chunk, "Quiet": True}
                )
            logger.info(f"B2 permanent purge successful ({server}, {len(versions_to_delete)} versions/markers) — key: {file_key}")
            return True

        client.delete_object(Bucket=bucket, Key=file_key)
        logger.info(f"B2 standard delete successful ({server}) — key: {file_key}")
        return True
    except ClientError as e:
        logger.error(f"B2 delete ClientError ({server}): {str(e)}")
        return False
    except Exception as e:
        logger.error(f"B2 delete unexpected error ({server}): {str(e)}")
        return False


def purge_orphaned_b2_files(active_keys=None, server="b2_1"):
    """
    Scans the specified Backblaze B2 server and permanently deletes:
    1. All lingering delete markers.
    2. All file versions whose key is not in active_keys (if active_keys is provided).
    """
    server = _normalize_server(server)
    try:
        _require_b2_config(server)
        client = _get_client(server)
        bucket = _get_bucket(server)
        paginator = client.get_paginator("list_object_versions")

        to_delete = []
        for page in paginator.paginate(Bucket=bucket):
            for m in page.get("DeleteMarkers", []):
                to_delete.append({"Key": m["Key"], "VersionId": m["VersionId"]})
            if active_keys is not None:
                for v in page.get("Versions", []):
                    if v["Key"] not in active_keys:
                        to_delete.append({"Key": v["Key"], "VersionId": v["VersionId"]})

        if to_delete:
            for i in range(0, len(to_delete), 1000):
                chunk = to_delete[i:i + 1000]
                client.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
            logger.info(f"B2 orphaned purge complete ({server}): purged {len(to_delete)} items.")
        return len(to_delete)
    except Exception as e:
        logger.error(f"Error purging orphaned B2 files ({server}): {e}")
        return 0


def generate_presigned_url(file_key, expiry_seconds=300, filename=None, as_attachment=False, server="b2_1"):
    """
    Generate a short-lived presigned URL for a private B2 file on the specified server.
    Default expiry: 5 minutes.
    """
    server = _normalize_server(server)
    try:
        _require_b2_config(server)
        client = _get_client(server)
        params = {"Bucket": _get_bucket(server), "Key": file_key}
        if filename:
            disposition_type = "attachment" if as_attachment else "inline"
            safe_filename = filename.replace('"', "")
            params["ResponseContentDisposition"] = f'{disposition_type}; filename="{safe_filename}"'

        url = client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expiry_seconds,
        )
        logger.info(f"Presigned URL generated ({server}) for key: {file_key}")
        return url
    except Exception as e:
        logger.error(f"B2 presigned URL error ({server}): {str(e)}")
        raise e
