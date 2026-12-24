from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class GuestCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    # Honeypot: real people never fill this hidden field.
    website: str | None = None
    turnstile_token: str | None = None


class GuestOut(BaseModel):
    token: str
    expires_at: datetime


class GuestLink(BaseModel):
    guest_token: str


class GuestResume(BaseModel):
    code: str = Field(min_length=10, max_length=200)


class MessageCreate(BaseModel):
    body: str = Field(default="", max_length=5000)
    client_message_id: str = Field(min_length=8, max_length=64)
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("body")
    @classmethod
    def strip(cls, value: str) -> str:
        return value.strip()


class StaffMessageCreate(MessageCreate):
    is_internal: bool = False


class AttachmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    filename: str
    mime_type: str
    size: int
    scan_status: str


class MessageOut(BaseModel):
    id: str
    seq: int
    sender_type: str
    sender_name: str | None
    body: str
    client_message_id: str | None = None
    created_at: datetime
    attachments: list[AttachmentOut] = Field(default_factory=list)


class NoteOut(BaseModel):
    id: str
    after_seq: int
    author_type: str
    author_name: str | None
    body: str
    created_at: datetime


class ConversationCreate(BaseModel):
    message: MessageCreate | None = None
    language: str = Field(default="en", max_length=8)


class ConversationOut(BaseModel):
    id: str
    mode: str
    last_seq: int
    unread: int = 0
    last_message_at: datetime
    created_at: datetime


class StaffConversationOut(ConversationOut):
    user_type: str
    display_name: str | None
    assigned_to: int | None
    assigned_name: str | None = None
    tags: list[str]
    queue: str
    version: int
    first_response_at: datetime | None
    last_customer_message_at: datetime | None
    preview: str | None = None


class ReadIn(BaseModel):
    seq: int = Field(ge=0)


class CallbackCreate(BaseModel):
    phone: str = Field(pattern=r"^\+?[0-9 ()\-]{7,20}$")
    preferred_at: datetime | None = None
    note: str | None = Field(default=None, max_length=500)


class CallbackOut(BaseModel):
    id: str
    conversation_id: str
    phone: str
    preferred_at: datetime | None
    note: str | None
    status: str
    created_at: datetime


class StatusOut(BaseModel):
    office_open: bool
    next_open_at: datetime | None
    agents_online: int
    ai_enabled: bool
    office_hours_text: str
