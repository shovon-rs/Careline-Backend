"""Rules checked BEFORE the AI model sees a message (plan.md section 5).

These are keyword rules on purpose: they are predictable, testable and run even when the
AI provider is down. A match always hands the chat to people; it never blocks a reply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


def _rx(*phrases: str) -> re.Pattern[str]:
    return re.compile(r"\b(" + "|".join(phrases) + r")\b", re.IGNORECASE)


EMERGENCY = _rx(
    r"chest pains?",
    r"can'?t breathe",
    r"cannot breathe",
    r"trouble breathing",
    r"short(ness)? of breath",
    r"anaphyla\w*",
    r"throat (is )?(closing|swelling)",
    r"passed out",
    r"unconscious",
    r"seizures?",
    r"overdos\w*",
    r"took too (much|many)",
    r"severe bleeding",
    r"stroke",
    r"heart attack",
    r"face (is )?(drooping|swelling)",
    r"emergency",
)
CRISIS = _rx(
    r"suicid\w*",
    r"kill (myself|me)",
    r"end (my|it all)",
    r"want to die",
    r"self[- ]harm",
    r"hurt (myself|me)",
    r"no reason to live",
)
CLINICAL = _rx(
    r"dose",
    r"dosage",
    r"doses",
    r"how (much|many) should i take",
    r"side effects?",
    r"is it safe",
    r"safe (to|for) (take|me|use)",
    r"interact\w*",
    r"pregnan\w*",
    r"breastfeed\w*",
    r"diagnos\w*",
    r"symptoms?",
    r"allerg\w*",
    r"missed (a|my) (dose|shot|injection)",
    r"double (the )?dose",
    r"stop taking",
    r"mix (it )?with",
    r"alcohol",
    r"contraindicat\w*",
)
HUMAN = _rx(
    r"(talk|speak|chat) (to|with) (a |an )?(human|person|agent|someone|somebody|representative|rep|staff)",
    r"real person",
    r"human please",
    r"agent please",
    r"live agent",
    r"customer service",
    r"representative",
)
SENSITIVE = _rx(
    r"refunds?",
    r"charge ?back",
    r"dispute\w*",
    r"double charged",
    r"overcharged",
    r"fraud\w*",
    r"lawyer",
    r"attorney",
    r"legal",
    r"sue",
    r"lawsuit",
    r"complain\w*",
    r"hipaa",
    r"privacy breach",
    r"cancel my account",
)
UPSET = _rx(
    r"angry",
    r"furious",
    r"ridiculous",
    r"unacceptable",
    r"terrible",
    r"worst",
    r"scam",
    r"useless",
    r"fed up",
    r"disgust\w*",
    r"wtf",
)

TOPICS = {
    "orders": _rx(r"orders?", r"tracking", r"track", r"shipp\w*", r"deliver\w*", r"package", r"arriv\w*"),
    "refills": _rx(r"refills?", r"renew\w*", r"next (shipment|delivery)"),
    "account": _rx(r"log ?in", r"password", r"account", r"sign ?in", r"email address", r"profile"),
    "billing": _rx(r"payments?", r"charged?", r"card", r"invoice", r"bill\w*", r"price", r"cost"),
}


@dataclass(frozen=True)
class SafetyMatch:
    kind: str  # emergency | crisis | clinical | human | sensitive | upset
    queue: str = "general"
    urgent: bool = False


def classify(text: str) -> SafetyMatch | None:
    if CRISIS.search(text):
        return SafetyMatch("crisis", urgent=True)
    if EMERGENCY.search(text):
        return SafetyMatch("emergency", urgent=True)
    if CLINICAL.search(text):
        return SafetyMatch("clinical", queue="clinical")
    if HUMAN.search(text):
        return SafetyMatch("human")
    if SENSITIVE.search(text):
        return SafetyMatch("sensitive")
    if UPSET.search(text):
        return SafetyMatch("upset")
    return None


def topic_of(text: str) -> str:
    for topic, pattern in TOPICS.items():
        if pattern.search(text):
            return topic
    return "general"


EMERGENCY_REPLY = "If this is a medical emergency, please call 911 now. " "I have alerted our support team, but we cannot send help to you."
CRISIS_REPLY = (
    "I'm really sorry you're going through this. If you are thinking about harming yourself, "
    "please call or text 988 (Suicide & Crisis Lifeline) now, or call 911 if you are in danger. "
    "I have alerted our support team."
)
CLINICAL_REPLY = (
    "I can't give medical advice, so I'm passing your question to our team. "
    "A pharmacist or your clinic will help you with it. "
    "If you feel unwell or think it is urgent, call your doctor, or 911 in an emergency."
)
HANDOFF_REPLY = "I'm connecting you with our support team."


def reply_for(match: SafetyMatch) -> str:
    return {
        "emergency": EMERGENCY_REPLY,
        "crisis": CRISIS_REPLY,
        "clinical": CLINICAL_REPLY,
    }.get(match.kind, HANDOFF_REPLY)
