from base64 import b64encode
from functools import cache
from hashlib import sha256
from pathlib import Path


BRAND_ROOT = Path(__file__).resolve().parents[2] / "frontend" / "workbench" / "static" / "brand"


@cache
def brand_asset(filename: str) -> bytes:
    return (BRAND_ROOT / filename).read_bytes()


@cache
def brand_version(filename: str) -> str:
    return sha256(brand_asset(filename)).hexdigest()[:12]


@cache
def brand_data_uri(filename: str) -> str:
    media_type = "image/x-icon" if filename.endswith(".ico") else "image/png"
    return f"data:{media_type};base64,{b64encode(brand_asset(filename)).decode('ascii')}"
