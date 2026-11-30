from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class Image(BaseModel):
    name: str
    createdAt: datetime
    likes: int = 0


class ImageOut(BaseModel):
    # None when the object cannot be resolved in MinIO or S3; a single missing
    # object should not fail the whole listing.
    object_url: Optional[str] = None
    name: str
    createdAt: datetime
    likes: int = 0


class LikeResponse(BaseModel):
    name: str
    likes: int = Field(default=0, ge=0)
    liked: bool = False
