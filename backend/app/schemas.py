from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class Image(BaseModel):
    name: str
    createdAt: datetime
    likes: int = 0
    views: int = 0
    last_viewed_at: Optional[datetime] = None
    tier: str = "cold"
    score: float = 0.0
    # WebP variant alongside the original (None when transcoding was
    # impossible or pointless); bytes_saved feeds the cost dashboard.
    variant: Optional[str] = None
    variant_bytes: int = 0
    original_bytes: int = 0
    bytes_saved: int = 0


class ImageOut(BaseModel):
    # None when the object cannot currently be resolved from the reachable
    # stores (missing, unreachable, or unconfigured); a single unresolvable
    # object should not fail the whole listing.
    object_url: Optional[str] = None
    # Presigned WebP variant for <picture> sources; None when no variant.
    variant_url: Optional[str] = None
    name: str
    createdAt: datetime
    likes: int = 0
    views: int = 0
    last_viewed_at: Optional[datetime] = None
    # Placement from the tiering worker (#11): hot = S3 copy, served
    # S3-first; s3 = S3 copy kept below the hot threshold; cold = MinIO.
    tier: str = "cold"
    score: float = 0.0
    variant: Optional[str] = None
    variant_bytes: int = 0
    original_bytes: int = 0
    bytes_saved: int = 0


class LikeResponse(BaseModel):
    name: str
    likes: int = Field(default=0, ge=0)
    liked: bool = False


class ViewResponse(BaseModel):
    name: str
    views: int = Field(default=0, ge=0)
