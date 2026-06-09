"""
Smoke Test — eriClaw 核心组件基本可用性测试

运行:
  python -m pytest tests/test_smoke.py -v      # 需要安装 pytest
  python tests/test_smoke.py                    # 独立运行（使用 unittest）
"""

import os
import sys
import tempfile
import time

# 确保 src 可导入
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ── Tests ──

def test_imports():
    """所有核心模块可以正常导入"""
    from src.safety import SensitiveMask
    from src.memory import MemoryManager
    from src.agent_core import Agent, estimate_tokens
    from src.skills import SkillManager
    from src.prompt import build_system_prompt
    print("  [OK] 导入所有核心模块")


def test_sensitive_mask():
    """SensitiveMask 能正确脱敏敏感信息"""
    from src.safety import SensitiveMask

    cases = [
        # (输入, 应包含)
        ("sk-ant-mysecretkey1234567890", "sk-ant-****"),
        ("sk-proj-openai-like-key-1234567890", "sk-****"),
        ("xoxb-slack-bot-token-1234567890", "xoxb-****"),
        ("xapp-slack-app-token-1234567890", "xapp-****"),
        ("ghp_123456789012345678901234567890123456", "ghp_****"),
        ("my password=supersecret", "password=****"),
        ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c", "eyJ****.****.****"),
        ("AKIA1234567890123456", "AKIA****"),
    ]

    for raw, expected_contain in cases:
        result = SensitiveMask.apply(raw)
        assert expected_contain in result, f"  [FAIL] 脱敏失败: {raw!r} -> {result!r} (期望包含 {expected_contain!r})"
    print(f"  [OK] {len(cases)} 种脱敏模式全部通过")


def test_sensitive_mask_keeps_normal_text():
    """SensitiveMask 不干扰正常文本"""
    from src.safety import SensitiveMask
    normal = "Hello, this is a normal message without secrets."
    assert SensitiveMask.apply(normal) == normal
    print("  [OK] 正常文本不受影响")


def test_memory_manager_basic():
    """MemoryManager 基本读写操作"""
    from src.memory import MemoryManager

    with tempfile.TemporaryDirectory() as tmpdir:
        mm = MemoryManager(tmpdir)

        # 初始无记忆
        assert mm.read_memory() == ""
        print("  [OK] 初始状态无记忆")

        # 写入记忆
        mm.update_memory("用户偏好: 使用 Python 开发")
        assert "Python" in mm.read_memory()
        print("  [OK] update_memory 写入成功")

        # 追加记忆
        mm.append_memory("工具偏好: 使用 Bash 执行命令")
        assert "Python" in mm.read_memory()
        assert "Bash" in mm.read_memory()
        print("  [OK] append_memory 追加成功")


def test_memory_manager_history():
    """MemoryManager 历史记录读写和搜索"""
    from src.memory import MemoryManager

    with tempfile.TemporaryDirectory() as tmpdir:
        mm = MemoryManager(tmpdir)

        # 追加历史
        mm.append_history("添加了用户登录功能", {"tokensBefore": 1000})
        mm.append_history("修复了数据库连接超时问题", {"tokensBefore": 2000})
        mm.append_history("重构了 API 路由层", {"tokensBefore": 3000})

        # 搜索
        results = mm.search_history("登录")
        assert len(results) == 1
        assert "登录" in results[0]["summary"]
        print("  [OK] 关键词搜索成功")

        results = mm.search_history("数据库")
        assert len(results) == 1
        print("  [OK] 关键词搜索 (数据库) 成功")

        # 无匹配
        results = mm.search_history("不存在的关键词")
        assert len(results) == 0
        print("  [OK] 无匹配时返回空列表")

        # 最近历史
        recent = mm.read_recent_history(2)
        assert len(recent) == 2
        assert "API 路由" in recent[-1]["summary"]
        print("  [OK] read_recent_history 返回正确")


def test_estimate_tokens():
    """token 估算函数正常工作"""
    from src.agent_core import estimate_tokens

    msgs = [
        {"role": "user", "content": "Hello, world!"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hi there!"}]},
    ]
    count = estimate_tokens(msgs)
    assert count > 0, f"  [FAIL] 估算 token 数应为正数，得到 {count}"
    print(f"  [OK] token 估算正常 ({count} tokens)")


def test_agent_creation():
    """Agent 可以正常创建"""
    from src.agent_core import Agent

    agent = Agent({
        "initialState": {
            "systemPrompt": "You are a test agent.",
            "model": {"id": "test-model", "provider": "anthropic", "baseUrl": ""},
            "tools": [],
        },
    })
    assert agent.system_prompt == "You are a test agent."
    assert agent.messages == []
    assert not agent.is_streaming
    print("  [OK] Agent 创建成功")


def test_agent_audit_log():
    """Agent audit_log 回调可以正常设置"""
    from src.agent_core import Agent

    audit_records = []

    async def fake_audit(tool_name, tool_call_id, args, is_error):
        audit_records.append({"name": tool_name, "error": is_error})

    agent = Agent({
        "initialState": {"model": {"id": "test"}, "tools": []},
        "auditLog": fake_audit,
    })
    assert agent.audit_log is fake_audit
    print("  [OK] Agent audit_log 回调注入正常")


def test_build_system_prompt():
    """system prompt 构建正常"""
    from src.prompt import build_system_prompt

    # 无记忆
    prompt = build_system_prompt("/workspace", "test-channel", memory="")
    assert "eriClaw" in prompt
    assert "test-channel" in prompt
    print("  [OK] system prompt 构建正常（无记忆）")

    # 有记忆
    prompt_with_memory = build_system_prompt("/workspace", "test-channel", memory="用户偏好: Python")
    assert "用户偏好" in prompt_with_memory
    print("  [OK] system prompt 构建正常（有记忆）")


def test_skill_scan_empty():
    """SkillManager 扫描空目录返回空列表"""
    from src.skills import SkillManager

    class FakeExecutor:
        async def exec(self, cmd, opts=None):
            class FakeResult:
                code = 0
                stdout = ""
                stderr = ""
            return FakeResult()

    with tempfile.TemporaryDirectory() as tmpdir:
        sm = SkillManager(tmpdir, FakeExecutor())
        skills = sm.list_skills()
        assert skills == []
        print("  [OK] SkillManager 扫描空目录返回空列表")


# ── 入口 ──

if __name__ == "__main__":
    tests = [
        ("Imports", test_imports),
        ("SensitiveMask 脱敏", test_sensitive_mask),
        ("SensitiveMask 正常文本", test_sensitive_mask_keeps_normal_text),
        ("MemoryManager 基本读写", test_memory_manager_basic),
        ("MemoryManager 历史记录", test_memory_manager_history),
        ("Token 估算", test_estimate_tokens),
        ("Agent 创建", test_agent_creation),
        ("Agent audit_log", test_agent_audit_log),
        ("System Prompt 构建", test_build_system_prompt),
        ("SkillManager 空扫描", test_skill_scan_empty),
    ]

    passed = 0
    failed = 0
    for name, fn in tests:
        try:
            print(f"{name}...")
            fn()
            passed += 1
        except Exception as e:
            print(f"  [FAIL] 失败: {e}")
            failed += 1

    print(f"\n结果: {passed} 通过, {failed} 失败")
    sys.exit(0 if failed == 0 else 1)
