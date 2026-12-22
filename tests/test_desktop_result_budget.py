"""Batch large observations while preserving the latest tool results and the prior wire messages."""

import pytest

from dom.desktop import tools, worker


@pytest.mark.parametrize("value,count", [("x" * 6000, 21), ("雨" * 5000, 20), ("<script>" * 377, 23)])
@pytest.mark.parametrize("prune", [True, False])
def test_large_results_do_not_need_thirty_calls_to_trigger_a_batch(value, count, prune):
    messages = []
    batch = worker._Results()
    for index in range(count):
        text = f"Page {index} " + value
        messages.append({"role": "tool", "tool_call_id": str(index), "content": tools.untrusted(text)})
        batch.add(index, text, "read_page", messages[-1]["content"])
    sent = messages.copy()
    batch.trim(messages, prune=prune)
    cut = count - worker.KEEP_RESULTS
    for index in range(cut):
        old = messages[index]
        assert old["tool_call_id"] == str(index) and len(old["content"]) < 800
        if prune:
            assert "read_page" in old["content"] and "pruned" in old["content"]
        else:
            assert "shortened" in old["content"] and f"Page {index} " in old["content"]
            assert "<script>" not in old["content"] and tools.UNTRUSTED_CLOSE in old["content"]
    assert all(len(msg["content"]) > 4000 for msg in sent)
    assert messages[cut:] == sent[cut:]
    for index in range(count, count + 3):
        messages.append({"role": "tool", "tool_call_id": str(index), "content": tools.untrusted(value)})
        batch.add(index, value, "read_page", messages[-1]["content"])
        before = messages.copy()
        batch.trim(messages, prune=prune)
        assert messages == before  # a large new result alone never churns the prefix
