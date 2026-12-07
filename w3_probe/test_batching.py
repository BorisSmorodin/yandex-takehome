"""Acceptance probe tests for W3. Temporary, do not merge."""

from __future__ import annotations

from w3_probe.batching import batch_items, total_batches


def test_batch_items_keeps_every_item() -> None:
    items = [f"item-{index}" for index in range(25)]

    batches = batch_items(items, size=10)

    assert [len(batch) for batch in batches] == [10, 10, 5]
    assert batches[0][-1] == "item-9"
    assert [item for batch in batches for item in batch] == items


def test_total_batches_rounds_up() -> None:
    assert total_batches(25, size=10) == 3
    assert total_batches(20, size=10) == 2
