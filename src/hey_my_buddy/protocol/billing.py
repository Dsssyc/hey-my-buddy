"""Secret-free billing labels from native account and provider metadata."""
from __future__ import annotations

UNKNOWN = "unknown"
#: The two funding kinds a native fact can establish; anything else reads as unknown.
KINDS = ("subscription", "metered")
#: Bounds of the two texts a fact carries beside its kind.
MAX_SOURCE = 200
MAX_OBSERVED_AT = 64


def fact(kind: str, source: str, observed_at: str) -> dict:
    return {"kind": kind if kind in KINDS else UNKNOWN,
            "source": source, "observedAt": observed_at}


def checked_fact(value: object) -> dict | None:
    """One billing fact as a native receipt carries it, or ``None`` for any other shape.

    A fact is exactly ``kind``, ``source`` and ``observedAt``: one of the three kinds
    and two bounded non-empty strings. Nothing is repaired here: a fact that cannot be
    read exactly is not a fact.
    """
    if not isinstance(value, dict) or set(value) != {"kind", "source", "observedAt"} \
            or value["kind"] not in (*KINDS, UNKNOWN):
        return None
    source, observed_at = value["source"], value["observedAt"]
    if not all(isinstance(item, str) and item.strip() and len(item) <= bound
               for item, bound in ((source, MAX_SOURCE), (observed_at, MAX_OBSERVED_AT))):
        return None
    return {"kind": value["kind"], "source": source, "observedAt": observed_at}


def native_provider(account: object, field: str) -> str:
    """Keep the harness's provider spelling; an absent identity stays unknown."""
    value = account.get(field) if isinstance(account, dict) else None
    return value if isinstance(value, str) and value.strip() else UNKNOWN


def codex_account(account: object, observed_at: str) -> dict:
    kind = UNKNOWN
    if isinstance(account, dict):
        if account.get("type") == "apiKey":
            kind = "metered"
        elif account.get("type") == "chatgpt" and account.get("planType") in (
                "plus", "pro", "team", "business", "enterprise", "edu"):
            kind = "subscription"
    return fact(kind, "codex/account-read", observed_at)


def claude_status(status: object, observed_at: str) -> dict:
    kind = UNKNOWN
    if isinstance(status, dict) and status.get("loggedIn") is True:
        method = status.get("authMethod")
        if status.get("apiProvider") == "anthropic" and method in ("claude.ai", "claudeai") and isinstance(status.get("subscriptionType"), str):
            kind = "subscription"
        # An API key and Claude's provider label do not establish the endpoint
        # or its funding. A redirected first-party API can still say anthropic.
    return fact(kind, "claude/auth-status", observed_at)


def zcode_access(access: object, observed_at: str) -> dict:
    return fact({"api-key": "metered", "zhipu-coding-plan-api-key": "subscription"}.get(access, UNKNOWN),
                "zcode/provider-access", observed_at)


def dsh_provider(provider: object, observed_at: str) -> dict:
    """The session's own model selector names the provider, and only the
    official DeepSeek API identity is known to be token-billed. DSH CLI
    0.2.1-rc.2's ACP handshake reports no authentication method
    (``authMethods`` is empty) and no account or balance field, so any other
    provider identity's funding is not established."""
    return fact("metered" if provider == "deepseek-official" else UNKNOWN,
                "dsh/provider-identity", observed_at)


def antigravity_tier(meta: object, observed_at: str) -> dict:
    """The consumer subscription tier ``agy acp`` returns with a new session.

    ``meta`` is the ``_meta`` object of the ``session/new`` answer. Antigravity
    CLI 1.5.22 carries the signed-in account's tier there as
    ``_meta.antigravity.tier``, observed as ``{"name": "Google AI Ultra", "id":
    "g1-ultra-tier", "upgradeUri": ""}``: every model the account exposes,
    Gemini, Orchestrator and Claude alike, draws on that one subscription. A
    tier outside the consumer subscription tiers establishes no funding. Nothing is read
    from the user's own credential or settings files."""
    tier = meta.get("antigravity") if isinstance(meta, dict) else None
    tier = tier.get("tier") if isinstance(tier, dict) else None
    tier_id = tier.get("id") if isinstance(tier, dict) else None
    name = tier.get("name") if isinstance(tier, dict) else None
    consumer = ((isinstance(tier_id, str) and tier_id in {"free-tier", "g1-pro-tier", "g1-ultra-tier"})
                or (isinstance(name, str) and name.casefold() in {"free", "google ai pro", "google ai ultra"}))
    return fact("subscription" if consumer else UNKNOWN, "antigravity/acp-session-meta", observed_at)
