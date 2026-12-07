"""T-12 determinism of C-side aggregation (spec §6.3, §7.3).

The same set of findings in any input order must produce the same output order
and the same cap truncation, and conflicting findings at one position must
resolve identically across runs. The aggregation lives in
``app.review_validation._normalize`` and is exercised through the public
``validate_review_response`` entry point.
"""

from __future__ import annotations

import hashlib
import json

from app.review_schema import IncompleteReason
from app.review_validation import ReviewCaps, ReviewValidationResult, validate_review_response

from tests.review_helpers import (
    CONTEXT,
    finding,
    payload_with_findings,
    wrap_json,
)

CHANGED_PATHS = frozenset(
    {"src/app.py", "src/new_module.py", "docs/old.md", "assets/logo.png", "docs/spaced name.md"}
)


def _validate(
    payload: dict[str, object], *, caps: ReviewCaps | None = None
) -> ReviewValidationResult:
    return validate_review_response(
        wrap_json(json.dumps(payload, ensure_ascii=False)),
        context=CONTEXT,
        changed_paths=CHANGED_PATHS,
        caps=caps,
    )


def _order(result: ReviewValidationResult) -> list[tuple[str, int, str]]:
    assert result.review is not None
    return [(item.severity.value, item.line, item.id) for item in result.review.findings]


def _digest(result: ReviewValidationResult) -> str:
    assert result.review is not None
    rendered = json.dumps(
        [item.model_dump() for item in result.review.findings],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(rendered.encode("utf-8")).hexdigest()


def _mixed_findings() -> list[dict[str, object]]:
    """Same severity + same path/line on purpose; distinct ids and titles.

    ``F-4``/``F-6`` share severity, path and line but differ in ``side``, so
    both survive dedup; only the ``id`` tie-break makes their relative order
    independent of the input order. Without that tie-break the reversed variant
    below would swap them.
    """
    return [
        finding(id="F-5", severity="major", path="src/app.py", line=3, title="Fifth"),
        finding(id="F-2", severity="critical", path="src/app.py", line=3, title="Second"),
        finding(id="F-9", severity="minor", path="src/new_module.py", line=1, title="Ninth"),
        finding(id="F-1", severity="critical", path="docs/old.md", line=2, title="First"),
        finding(id="F-7", severity="minor", path="src/app.py", line=3, title="Seventh"),
        finding(id="F-6", severity="major", path="src/app.py", line=5, side="RIGHT", title="Sixth"),
        finding(id="F-4", severity="major", path="src/app.py", line=5, side="LEFT", title="Fourth"),
        finding(id="F-3", severity="nit", path="docs/spaced name.md", line=1, title="Third"),
    ]


def test_same_findings_in_any_order_yield_the_same_order_and_hash() -> None:
    findings = _mixed_findings()
    baseline = _validate(payload_with_findings(findings))
    assert baseline.ok is True

    expected_order = _order(baseline)
    expected_digest = _digest(baseline)

    # Reverse, rotations and a full permutation must all normalize identically.
    variants = [
        list(reversed(findings)),
        findings[2:] + findings[:2],
        findings[4:] + findings[:4],
        [findings[index] for index in (3, 0, 5, 7, 2, 6, 4, 1)],
    ]
    for variant in variants:
        result = _validate(payload_with_findings(variant))
        assert result.ok is True
        assert _order(result) == expected_order
        assert _digest(result) == expected_digest


def test_repeated_runs_are_byte_identical() -> None:
    payload = payload_with_findings(_mixed_findings())

    first = _validate(payload)
    second = _validate(payload)

    assert _order(first) == _order(second)
    assert _digest(first) == _digest(second)


def test_cap_truncation_is_independent_of_input_order() -> None:
    # 30 findings, inline cap 5: the *set* kept must not depend on input order.
    findings = [
        finding(
            id=f"F-{index:02d}",
            severity="minor",
            path="src/app.py",
            line=index + 1,
            title=f"Note {index}",
        )
        for index in range(30)
    ]
    caps = ReviewCaps(max_findings=40, max_inline_findings=5)

    forward = _validate(payload_with_findings(findings), caps=caps)
    backward = _validate(payload_with_findings(list(reversed(findings))), caps=caps)

    assert forward.review is not None
    assert backward.review is not None
    assert [item.id for item in forward.review.findings] == [
        item.id for item in backward.review.findings
    ]
    assert len(forward.review.findings) == 5
    assert _order(forward) == _order(backward)
    assert forward.review.incomplete_reason is IncompleteReason.INLINE_LIMIT


def test_conflicting_findings_at_one_position_are_stable_across_runs() -> None:
    # Two different texts at the identical position (same severity): the spec
    # keeps the first *after* the deterministic sort, i.e. the one with the
    # lower id, regardless of input order.
    findings = [
        finding(id="F-b", severity="major", path="src/app.py", line=3, title="Later id"),
        finding(id="F-a", severity="major", path="src/app.py", line=3, title="First id"),
    ]

    first = _validate(payload_with_findings(findings))
    second = _validate(payload_with_findings(list(reversed(findings))))

    assert first.review is not None
    assert second.review is not None
    assert [item.id for item in first.review.findings] == ["F-a"]
    assert [item.id for item in second.review.findings] == ["F-a"]
    assert first.review.incomplete_reason is IncompleteReason.DEDUP_CONFLICT
    assert second.review.incomplete_reason is IncompleteReason.DEDUP_CONFLICT
    assert _digest(first) == _digest(second)


def test_higher_severity_wins_regardless_of_input_order() -> None:
    findings = [
        finding(id="F-minor", severity="minor", path="src/app.py", line=3),
        finding(id="F-major", severity="major", path="src/app.py", line=3),
    ]

    forward = _validate(payload_with_findings(findings))
    backward = _validate(payload_with_findings(list(reversed(findings))))

    assert forward.review is not None
    assert backward.review is not None
    assert forward.review.findings[0].id == "F-major"
    assert backward.review.findings[0].id == "F-major"
    assert _digest(forward) == _digest(backward)
