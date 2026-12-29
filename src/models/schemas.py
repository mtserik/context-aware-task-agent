from typing import Optional
from pydantic import BaseModel


class ChatRequest(BaseModel):
    message: str
    thread_id: str = "default-thread"
    image_base64: Optional[str] = None
    image_media_type: str = "image/jpeg"


class ChatResponse(BaseModel):
    response: str
    spoken_text: Optional[str] = None
