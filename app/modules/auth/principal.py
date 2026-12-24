from __future__ import annotations

from dataclasses import dataclass, field

# Dosevana user types (users.userable_type) mapped to the article audience they can read.
AUDIENCE_BY_USER_TYPE = {
    "patient": "patient",
    "customer": "clinic",
    "customer_standard_user": "clinic",
    "client": "client",
    "accountant": "client",
    "client_standard_user": "client",
    "guest": "guest",
}

SUPPORT_ROLES = ("agent", "lead")


@dataclass(frozen=True)
class Principal:
    """Who is calling. Built only from a verified token, never from request input."""

    kind: str  # "user" | "guest"
    user_type: str
    user_id: int | None = None
    guest_id: int | None = None
    clinic_id: int | None = None
    client_id: int | None = None
    patient_id: int | None = None
    support_role: str | None = None
    mfa: bool = False
    issued_at: int = 0
    expires_at: int = 0
    raw_token: str = field(default="", repr=False)

    @property
    def key(self) -> str:
        return f"u:{self.user_id}" if self.kind == "user" else f"g:{self.guest_id}"

    @property
    def is_staff(self) -> bool:
        return self.kind == "user" and self.support_role in SUPPORT_ROLES

    @property
    def is_lead(self) -> bool:
        return self.kind == "user" and self.support_role == "lead"

    @property
    def audience(self) -> str:
        return AUDIENCE_BY_USER_TYPE.get(self.user_type, "none")

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "user_type": self.user_type,
            "user_id": self.user_id,
            "guest_id": self.guest_id,
            "clinic_id": self.clinic_id,
            "client_id": self.client_id,
            "patient_id": self.patient_id,
            "support_role": self.support_role,
            "mfa": self.mfa,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Principal:
        return cls(**{k: data.get(k) for k in cls.__dataclass_fields__ if k != "raw_token"})
