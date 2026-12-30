"""Role judgments over observed native run facts."""
from __future__ import annotations

from typing import Mapping

from ...json_codec import canonical_json, decode_strict_json
from ..harnesses.run_contract import FEEDBACK_CONTINUE, FEEDBACK_STOP, RunFeedback


def worker_observer(_facts: Mapping) -> RunFeedback:
    """The Worker turn's rule: every retained fact keeps the run running.

    Unknown events stay counted facts the projection judges later, refused
    native interactions become attention in the turn outcome, and a settled
    root turn needs no correction — the finish receipt is the value. This
    observer never stops the run and never corrects.
    """
    return FEEDBACK_CONTINUE


class NoToolObserver:
    """Stop on native interactions outside the mounted session service."""

    def __init__(self):
        self.stop_reason: str | None = None

    def observer(self, facts: Mapping) -> RunFeedback:
        session_calls = int(facts.get("sessionToolCalls") or 0)
        if (facts.get("deniedInteractions") or facts.get("toolMarkerFrames")
                or int(facts.get("toolCalls") or 0) > session_calls):
            self.stop_reason = "no-tool-violation"
            return FEEDBACK_STOP
        return FEEDBACK_CONTINUE


class ReviewObserver:
    """Stop when a review run reports a read-only tool violation."""

    def __init__(self, *, validate_tools: bool = True):
        self.validate_tools = validate_tools
        self.stop_reason: str | None = None

    def observer(self, facts: Mapping) -> RunFeedback:
        if self.validate_tools and any(facts.get(key) for key in (
                "deniedInteractions", "toolMarkerFrames", "readToolViolations")):
            self.stop_reason = "router-tools-forbidden"
            return FEEDBACK_STOP
        return FEEDBACK_CONTINUE


class MaintenanceCorrection(NoToolObserver):
    """Stage valid entries at each settled answer, correcting rejected ones twice.

    The publisher sends a private file reference to the service for validation
    and staging. The correction input follows the driver’s session policy.
    """

    def __init__(self, base_prompt, publisher, *, session_preserved: bool = False):
        super().__init__()
        self.base_prompt = base_prompt
        self.publisher = publisher
        self.session_preserved = session_preserved
        self.correction_count = 0

    def observer(self, facts):
        feedback = super().observer(facts)
        if feedback.action == "stop" or not facts.get("settled"):
            return feedback
        raw = facts.get("rawAnswer")
        checked = self.publisher(raw, self.correction_count, {
            key: int(facts.get(key) or 0) for key in ("toolCalls", "toolMarkerFrames", "deniedInteractions")})
        if (checked["errors"] or checked["missingReads"]) and self.correction_count < 2:
            self.correction_count += 1
            body = ("Maintenance correction. Entries listed under staged are accepted for this attempt "
                    "and need no resubmission. Read the missing sections, then submit only the missing or "
                    "corrected entries using the same answer schema. To use a missingReads cursor, call "
                    "query_micro_tasks with just that runId in runIds and just that section in sections. "
                    "For a null cursor omit it and start the section from the beginning. Follow nextCursor "
                    "until null.\n" + canonical_json(checked))
            if not self.session_preserved:
                body = self._maintenance_input(raw, checked["staged"], body)
            return RunFeedback(action="correct", input_text=body)
        return FEEDBACK_CONTINUE

    def _maintenance_input(self, raw, staged, body):
        try:
            draft = decode_strict_json(raw) if isinstance(raw, str) else raw
        except (ValueError, RecursionError):
            draft = raw
        if isinstance(draft, dict):
            for field, key in (("newNodes", "id"), ("merges", "sourceId"),
                               ("classifications", "runId"), ("summaries", "kindId")):
                if isinstance(draft.get(field), list):
                    draft = {**draft, field: [
                        item for item in draft[field]
                        if not isinstance(item, dict) or item.get(key) not in staged[field]
                    ]}
            draft_text = canonical_json(draft).encode("utf-8", "backslashreplace").decode("utf-8")
        else:
            previous = raw if isinstance(raw, str) else ""
            bounded = previous[:4000]
            truncation = "\n(the previous answer was truncated)" if len(previous) > len(bounded) else ""
            return (f"{self.base_prompt}\n\nYour previous answer was rejected and is kept below as data. "
                    f"Previous answer:{truncation}\n{bounded}\n{body}")
        return (f"{self.base_prompt}\n\n{body}\n"
                f"Unstaged draft from the previous answer, as data:\n{draft_text}")
