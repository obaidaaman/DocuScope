import os
import re
from typing import Optional
from dotenv import load_dotenv
import boto3
load_dotenv()


def _get_s3_settings() -> dict:
    return {
        "endpoint_url": (os.getenv("S3_ENDPOINT_URL") or "").strip(),
        "access_key": (os.getenv("S3_ACCESS_KEY_ID") or "").strip(),
        "secret_key": (os.getenv("S3_SECRET_ACCESS_KEY") or "").strip(),
        "bucket": (os.getenv("S3_BUCKET_NAME") or "superdocs").strip(),
        "region": (os.getenv("S3_REGION") or "us-east-1").strip(),
    }


def is_s3_configured() -> bool:
    cfg = _get_s3_settings()
    return bool(cfg["endpoint_url"] and cfg["access_key"] and cfg["secret_key"] and cfg["bucket"])


def sanitize_s3_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "file.pdf").strip())
    return cleaned.strip("_") or "file.pdf"


def _build_s3_client():
    
    from botocore.config import Config

    cfg = _get_s3_settings()
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpoint_url"],
        aws_access_key_id=cfg["access_key"],
        aws_secret_access_key=cfg["secret_key"],
        region_name=cfg["region"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
        ),
    )


def upload_file_to_s3(local_path: str, s3_key: str, content_type: str = "application/pdf") -> Optional[str]:

    if not is_s3_configured():
        return None
    cfg = _get_s3_settings()
    try:
        client = _build_s3_client()
        client.upload_file(
            Filename=local_path,
            Bucket=cfg["bucket"],
            Key=s3_key,
            ExtraArgs={"ContentType": content_type},
        )
        print(f"[S3 STORAGE] Uploaded {os.path.basename(local_path)} -> s3://{cfg['bucket']}/{s3_key}")
        return s3_key
    except Exception as e:
        print(f"[S3 STORAGE WARN] Failed to upload file to {s3_key}: {e}")
        return None


def upload_bytes_to_s3(data: bytes, s3_key: str, content_type: str = "application/pdf") -> Optional[str]:
   
    if not is_s3_configured():
        return None
    cfg = _get_s3_settings()
    try:
        client = _build_s3_client()
        client.put_object(
            Bucket=cfg["bucket"],
            Key=s3_key,
            Body=data,
            ContentType=content_type,
        )
        print(f"[S3 STORAGE] Uploaded {len(data)} bytes -> s3://{cfg['bucket']}/{s3_key}")
        return s3_key
    except Exception as e:
        print(f"[S3 STORAGE WARN] Failed to upload bytes to {s3_key}: {e}")
        return None


def generate_s3_presigned_url(
    s3_key: Optional[str],
    filename: Optional[str] = None,
    inline: bool = True,
    expires_in: int = 3600,
    content_type: str = "application/pdf",
) -> Optional[str]:
    
    if not s3_key or not is_s3_configured():
        return None
    cfg = _get_s3_settings()
    try:
        client = _build_s3_client()
        params = {"Bucket": cfg["bucket"], "Key": s3_key}
        if filename:
            disp = "inline" if inline else "attachment"
            safe_name = sanitize_s3_filename(filename)
            params["ResponseContentDisposition"] = f'{disp}; filename="{safe_name}"'
            params["ResponseContentType"] = content_type
        return client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
        )
    except Exception as e:
        print(f"[S3 STORAGE WARN] Failed to generate presigned URL for {s3_key}: {e}")
        return None
