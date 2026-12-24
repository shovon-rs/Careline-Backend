"""Redis channel names. Internal notes go only to the staff channel of a conversation."""


def conversation(public_id: str) -> str:
    return f"careline:conv:{public_id}"


def conversation_staff(public_id: str) -> str:
    return f"careline:staffconv:{public_id}"


INBOX = "careline:inbox"


def access(principal_key: str) -> str:
    return f"careline:access:{principal_key}"
