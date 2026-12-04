"""网页会话兜底逻辑的回归测试（避免 'NoneType' 崩溃）。"""

from planner import SessionManager
from web_ui import PlannerSession


def make_config(tmp_path):
    return {
        "ai": {
            "provider": "deepseek",
            "timeout": 10,
            "retries": 1,
            "deepseek": {
                "api_key": "sk-test",
                "base_url": "https://example.com/v1",
                "model": "deepseek-chat",
                "max_tokens": 100,
                "temperature": 0.8,
            },
        },
        "novel": {"min_words_per_chapter": 100, "max_words_per_chapter": 200},
        "output": {"directory": str(tmp_path), "format": "txt", "separator": True},
    }


def test_opens_existing_session_on_start(tmp_path):
    """存在历史会话但未打开时，启动网页应自动打开最近会话而不是崩溃。"""
    config = make_config(tmp_path)
    mgr = SessionManager(config)
    _p, sid = mgr.create(name="旧会话")

    ps = PlannerSession(config)
    st = ps.state()
    assert st["current_id"] == sid
    assert st["sessions"][0]["id"] == sid


def test_creates_default_session_when_empty(tmp_path):
    """没有任何项目时，启动网页应自动新建默认项目。"""
    config = make_config(tmp_path)
    ps = PlannerSession(config)
    st = ps.state()
    assert st["current_id"] != ""
    assert len(st["sessions"]) == 1
    assert st["sessions"][0]["name"] == "未命名项目 1"


def test_chat_works_after_restart(tmp_path):
    """重启后直接聊天（不先请求状态）也不应崩溃。"""
    config = make_config(tmp_path)
    mgr = SessionManager(config)
    _p, sid = mgr.create(name="旧会话")

    ps = PlannerSession(config)
    result = ps.chat("看看要素")  # 命令路径，不触发真实 API
    assert result["action"] == "brief"
    assert ps.manager.current_id == sid
