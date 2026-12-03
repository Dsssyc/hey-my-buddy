from ....protocol.session_coverage import Evidenced, SessionCoverage, Unverified

#: The Track 0 probes (real ``agy acp`` on macOS ARM64, 2026-12-02) recorded these update
#: shapes in the note's facts section; the fixture transcribes them and the probe
#: re-records them on purpose.
_SOURCE = ("docs/research/2026-12-02-antigravity-acp-track0-probes.md#看到的事实;"
           "tests/probes/antigravity_acp_probe.py;"
           "tests/python/buddy/harnesses/antigravity/fixtures/session-content-antigravity-cli-1.5.22.json")
_RECORDED = Evidenced(version="Antigravity CLI 1.5.22", source=_SOURCE)

COVERAGE: SessionCoverage = {
    "messages": _RECORDED,
    # `agent_thought_chunk` streamed at thought level `high`; a low thought level can
    # still count thought tokens without emitting a chunk.
    "reasoning": _RECORDED,
    "tool-input": _RECORDED,
    "tool-output": _RECORDED,
    # No plan notification appeared in the recorded turns; its absence is not proven.
    "plan": Unverified(),
}
