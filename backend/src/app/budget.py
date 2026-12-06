"""Per-resident daily allowance of Gemini-backed lines (praise, notices, いただきます checks).

Past the allowance the app keeps working with the fixed fallback lines, so one account
cannot run up the shared model bill or quota for everyone else.
"""
from datetime import UTC, datetime

DAILY_MODEL_CALLS = 100


def take(store, uid, now=None):
    """Use one model-backed action for uid today; False once today's allowance is spent."""
    day = (now or datetime.now(UTC)).date().isoformat()
    path = f"llm_usage/{uid}"

    def run(tx):
        if tx.get(f"account_deletions/{uid}"):  # a late request after deletion leaves nothing behind
            return False
        record = tx.get(path) or {}
        used = record.get("count", 0) if record.get("day") == day else 0
        if used >= DAILY_MODEL_CALLS:
            return False
        tx.set(path, {"day": day, "count": used + 1})
        return True

    return store.atomic(run)


def praise_for(app, uid):
    """The house's praise writer, or one that only uses the fixed lines once uid's
    allowance for today is spent."""
    if getattr(app.state.praise, "client", None) is None or take(app.state.store, uid):
        return app.state.praise
    from dataclasses import replace

    from .services import Praise
    return Praise(replace(app.state.settings, praise_backend="fallback"))


DAILY_UPLOADS = 100


def take_upload(store, uid, now=None):
    """Use one upload from uid's daily allowance; False once it is spent."""
    day = (now or datetime.now(UTC)).date().isoformat()
    path = f"upload_usage/{uid}"

    def run(tx):
        if tx.get(f"account_deletions/{uid}"):
            return False
        record = tx.get(path) or {}
        used = record.get("count", 0) if record.get("day") == day else 0
        if used >= DAILY_UPLOADS:
            return False
        tx.set(path, {"day": day, "count": used + 1})
        return True

    return store.atomic(run)
