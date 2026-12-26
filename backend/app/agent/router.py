from __future__ import annotations

import re
from dataclasses import dataclass

# Deterministic, zero-LLM-call intent router executed before the agent loop.
#
# Why this exists:
# Small local models (like qwen2.5:3b) occasionally satisfy an email request by
# calling db_query and stopping early, or answer a policy question without
# searching the policy documents. By classifying obvious intents with simple
# regex rules first, the graph can:
#   1. Record the detected intent in state/steps for transparency.
#   2. Require email_draft to be called before finishing on draft/write/send/email
#      requests (allowing db_query first when no email address is inline or
#      when the prompt also asks to find/shortlist candidates).
#   3. Allow db_query first on lookup/list/find/shortlist requests.
#   4. Nudge document_search on policy/interview/FAQ questions.

_EMAIL_ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_REFUSAL_WRITE_RE = re.compile(
    r"\b(?:delete|drop|remove|erase|wipe|truncate|modify|update|edit)\b.*\b(?:candidate|candidates|database|db|record|records|job|jobs|posting|postings)\b",
    re.IGNORECASE,
)

# Policy / FAQ questions (checked BEFORE email verbs so "What is our policy on outreach emails?"
# routes to document_search instead of email_draft).
_DOC_POLICY_RE = re.compile(
    r"\b(?:policy|policies|guideline|guidelines|faq|interview\s+rounds?|interview\s+process|"
    r"ppo|pre-placement|remote\s+work|hybrid|privacy|eligibility\s+criteria|minimum\s+cgpa\s+for|"
    r"outreach\s+policy|opt-out\s+policy|how\s+many\s+interview)\b",
    re.IGNORECASE,
)

# Action verbs indicating the user wants an email draft created.
_EMAIL_INTENT_RE = re.compile(
    r"\b(?:draft|write|compose|send|email|reach\s+out|"
    r"put\s+together\s+(?:an?\s+)?(?:\w+\s+)?(?:email|note|message|draft)|"
    r"prepare\s+(?:an?\s+)?(?:\w+\s+)?(?:email|note|message|draft)|"
    r"outreach\s+(?:email|note|message)|"
    r"shoot\s+an?\s+(?:email|note|message)|"
    r"drop\s+an?\s+(?:email|note|message)|follow[- ]?up\s+email)\b",
    re.IGNORECASE,
)

# Guard against false email matches like "What is our policy on automated outreach emails?"
_QUESTION_ABOUT_POLICY_RE = re.compile(
    r"\b(?:what\s+is\s+our|tell\s+me\s+about\s+our|explain\s+our|policy\s+on|rules?\s+for|guidelines?\s+(?:on|for))\b",
    re.IGNORECASE,
)

_LOOKUP_INTENT_RE = re.compile(
    r"\b(?:find|list|show|lookup|look\s+up|shortlist|search\s+(?:candidates|jobs|database)|"
    r"which\s+candidates|who\s+knows|who\s+has|open\s+jobs?|open\s+postings?|job\s+postings?|"
    r"profile\s+for|details?\s+for|candidates?\s+(?:with|from|in|who))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IntentResult:
    intent: str  # "email" | "lookup_and_email" | "lookup" | "document" | "refusal_write" | "general"
    required_tools: tuple[str, ...]
    allow_lookup_first: bool
    inline_emails: tuple[str, ...]
    explanation: str


def classify_intent(prompt: str) -> IntentResult:
    """Classify a user prompt deterministically using simple keyword/regex rules."""
    text = (prompt or "").strip()
    if not text:
        return IntentResult("general", (), False, (), "Empty prompt.")

    inline_emails = tuple(dict.fromkeys(m.lower() for m in _EMAIL_ADDRESS_RE.findall(text)))

    # 1. Destructive DB operations must be refused politely (AgentFlow is read-only).
    if _REFUSAL_WRITE_RE.search(text):
        return IntentResult(
            intent="refusal_write",
            required_tools=(),
            allow_lookup_first=False,
            inline_emails=inline_emails,
            explanation="Prompt asks to modify/delete data; AgentFlow is read-only.",
        )

    has_doc = bool(_DOC_POLICY_RE.search(text))
    is_policy_question = has_doc and bool(_QUESTION_ABOUT_POLICY_RE.search(text))
    has_email = bool(_EMAIL_INTENT_RE.search(text)) and not is_policy_question
    has_lookup = bool(_LOOKUP_INTENT_RE.search(text))

    # Avoid treating pure "Look up priya.mock@example.com" as email intent just because it has an @ email.
    if has_email and has_lookup:
        return IntentResult(
            intent="lookup_and_email",
            required_tools=("db_query", "email_draft"),
            allow_lookup_first=True,
            inline_emails=inline_emails,
            explanation="Prompt combines data lookup and email drafting; allow db_query first, then require email_draft.",
        )

    if has_email:
        # If the prompt already contains recipient email address(es), the model can call
        # email_draft immediately. If only a name is given, allow db_query first.
        allow_lookup = len(inline_emails) == 0
        return IntentResult(
            intent="email",
            required_tools=("email_draft",),
            allow_lookup_first=allow_lookup,
            inline_emails=inline_emails,
            explanation=(
                "Prompt requests drafting/writing/sending an email with inline recipient(s); require email_draft."
                if inline_emails
                else "Prompt requests drafting/writing/sending an email; allow lookup for recipient email and require email_draft."
            ),
        )

    if has_doc and not has_lookup:
        return IntentResult(
            intent="document",
            required_tools=("document_search",),
            allow_lookup_first=False,
            inline_emails=inline_emails,
            explanation="Prompt asks about policies, interview guidelines, or FAQs; require document_search.",
        )

    if has_lookup:
        return IntentResult(
            intent="lookup",
            required_tools=("db_query",),
            allow_lookup_first=True,
            inline_emails=inline_emails,
            explanation="Prompt requests looking up candidates or job postings; allow db_query first.",
        )

    return IntentResult(
        intent="general",
        required_tools=(),
        allow_lookup_first=False,
        inline_emails=inline_emails,
        explanation="No specialized tool intent matched; let the agent decide or respond politely.",
    )
