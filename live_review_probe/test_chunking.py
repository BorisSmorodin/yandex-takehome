"""Temporary T-10 live-review probe tests. Do not merge."""

from __future__ import annotations

from live_review_probe.chunking import chunk_findings


def test_chunk_findings_keeps_full_chunks() -> None:
    findings = [f"finding-{index}" for index in range(50)]

    chunks = chunk_findings(findings)

    assert [len(chunk) for chunk in chunks] == [25, 25]
    assert chunks[0][-1] == "finding-24"
    assert chunks[1][0] == "finding-25"
    assert chunks[1][-1] == "finding-49"
