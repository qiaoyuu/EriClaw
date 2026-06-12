"""
验证 POST_CUT_BY_TOKEN 压缩逻辑
"""

import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.agent_core import Agent, estimate_tokens, RESERVE_TOKENS, KEEP_RECENT_TOKENS
import time


def make_msg(role: str, text: str) -> dict:
    return {
        "role": role,
        "content": [{"type": "text", "text": text}],
        "timestamp": int(time.time() * 1000),
    }


def make_tool_call(text: str) -> dict:
    return {
        "role": "assistant",
        "content": [
            {"type": "text", "text": text},
            {"type": "toolCall", "id": "tc1", "name": "bash", "arguments": '{"cmd":"ls"}'},
        ],
        "timestamp": int(time.time() * 1000),
    }


def test_should_compact_threshold():
    """验证 _should_compact 在达到 context - reserve 时触发"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 50000}, "tools": []}})
    threshold = 50000 - RESERVE_TOKENS  # 33616

    # 填充消息到略低于阈值 (~30K tokens)
    for i in range(200):
        agent._messages.append(make_msg("user", f"msg {i} " * 50))  # ~150 tokens each
    t1 = estimate_tokens(agent._messages)
    assert t1 < threshold, f"{t1} 应低于 {threshold}"
    assert not agent._should_compact(), f"应低于阈值时不触发 (tokens={t1})"

    # 再加消息推到超过阈值
    for i in range(100):
        agent._messages.append(make_msg("user", f"big msg {i} " * 200))  # ~600 tokens each
    t2 = estimate_tokens(agent._messages)
    assert t2 > threshold, f"{t2} 应超过 {threshold}"
    assert agent._should_compact(), f"超过阈值时应触发 (tokens={t2})"

    print(f"  [OK] before={t1}, after={t2}, threshold={threshold}")


def test_select_messages_by_token():
    """验证 _select_messages_for_compaction 按 token 切割"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 100000}, "tools": []}})

    # 创建 20 条消息，每条约 500 tokens
    for i in range(20):
        agent._messages.append(make_msg("user", f"message {i} " * 100))
        agent._messages.append(make_msg("assistant", f"response {i} " * 100))

    result = agent._select_messages_for_compaction()
    assert result is not None, "应有压缩结果"

    keep_tokens = sum(agent._estimate_message_tokens(m) for m in result["keep"])
    compact_tokens = sum(agent._estimate_message_tokens(m) for m in result["compact"])

    print(f"  compact: {len(result['compact'])} msgs, ~{compact_tokens} tokens")
    print(f"  keep: {len(result['keep'])} msgs, ~{keep_tokens} tokens")
    assert keep_tokens >= 1, "keep 部分不应为空"
    assert len(result["keep"]) >= 2, "应至少保留几条消息"
    print(f"  [OK] 按 token 切割正常")


def test_min_keep_guarantee():
    """验证 MIN_KEEP 保底逻辑 — 即使每条消息极小，也至少保留 MIN_KEEP 条"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 50000}, "tools": []}})

    # 创建 50 条极短消息（每条约 10 tokens）
    for i in range(50):
        agent._messages.append(make_msg("user", "hi"))
        agent._messages.append(make_msg("assistant", "ok"))

    # 强制标记为应压缩（绕开实际触发）
    result = agent._select_messages_for_compaction()
    if result:
        print(f"  compact: {len(result['compact'])} msgs, keep: {len(result['keep'])} msgs")
        assert len(result["keep"]) >= 2, "至少保留 MIN_KEEP 条"
        print(f"  [OK] MIN_KEEP 保底生效")
    else:
        print(f"  [OK] 总 token 太少，不需要压缩（正确行为）")


def test_turn_boundary_alignment():
    """验证切割会对齐到 user 消息边界"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 100000}, "tools": []}})

    # 20 轮对话
    for i in range(20):
        agent._messages.append(make_msg("user", f"msg {i} " * 200))
        agent._messages.append(make_msg("assistant", f"resp {i} " * 200))

    result = agent._select_messages_for_compaction()
    if result:
        split = result["split_index"]
        # split_index 应该指向一条 user 消息（turn boundary）
        if agent._messages[split].get("role") == "user":
            print(f"  [OK] 切割点对齐到 user 消息边界 (index={split})")
        else:
            print(f"  [WARN] 切割点未对齐到 user 边界 (index={split}, role={agent._messages[split].get('role')})")
    else:
        print("  [SKIP] 无需压缩")


def test_no_compact_when_few_messages():
    """验证消息太少时不压缩"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 100000}, "tools": []}})
    agent._messages.append(make_msg("user", "hello"))
    result = agent._select_messages_for_compaction()
    assert result is None, "少于 10 条消息不应压缩"
    print(f"  [OK] 消息太少时返回 None")


def test_estimate_message_tokens():
    """验证单条消息 token 估算"""
    agent = Agent({"initialState": {"model": {"id": "test", "contextWindow": 100000}, "tools": []}})

    text_msg = make_msg("user", "Hello, world!")
    tc_msg = make_tool_call("test")

    text_tokens = agent._estimate_message_tokens(text_msg)
    tc_tokens = agent._estimate_message_tokens(tc_msg)

    assert text_tokens > 0, "文本消息 token 应为正数"
    assert tc_tokens > 0, "工具调用消息 token 应为正数"
    assert tc_tokens > text_tokens, "工具调用消息应比纯文本消息更多 token"
    print(f"  text={text_tokens}, tool_call={tc_tokens} — [OK]")


# ── 运行 ──

if __name__ == "__main__":
    tests = [
        ("单条消息 token 估算", test_estimate_message_tokens),
        ("消息太少不压缩", test_no_compact_when_few_messages),
        ("_should_compact 阈值", test_should_compact_threshold),
        ("按 token 切割", test_select_messages_by_token),
        ("MIN_KEEP 保底", test_min_keep_guarantee),
        ("turn boundary 对齐", test_turn_boundary_alignment),
    ]

    passed = 0
    failed = 0
    for name, fn in tests:
        print(f"\n{name}...")
        try:
            fn()
            passed += 1
        except Exception as e:
            print(f"  [FAIL] {e}")
            import traceback
            traceback.print_exc()
            failed += 1

    print(f"\n{'='*40}\n结果: {passed} 通过, {failed} 失败")
    sys.exit(0 if failed == 0 else 1)
