"""会话管理单元测试。"""

import os

from planner import SessionManager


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


def test_create_and_list(tmp_path):
    mgr = SessionManager(make_config(tmp_path))
    assert mgr.list() == []

    _p1, sid1 = mgr.create(name="古言本")
    assert os.path.exists(mgr._path(sid1))
    assert mgr.list()[0]["name"] == "古言本"

    _p2, sid2 = mgr.create()
    assert len(mgr.list()) == 2
    assert mgr.current_id == sid2


def test_persist_and_reopen(tmp_path):
    mgr = SessionManager(make_config(tmp_path))
    p1, sid1 = mgr.create(name="会话A")
    p1._merge_brief({"genre": "古言重生", "synopsis": "女主重生复仇"})
    p1._autosave()

    mgr2 = SessionManager(make_config(tmp_path))
    p = mgr2.open(sid1)
    assert p.brief["genre"] == "古言重生"
    assert p.brief["synopsis"] == "女主重生复仇"
    assert mgr2.list()[0]["ready"] is True


def test_delete_current_switches_to_other(tmp_path):
    mgr = SessionManager(make_config(tmp_path))
    _p1, sid1 = mgr.create()
    _p2, sid2 = mgr.create()
    assert mgr.current_id == sid2

    mgr.delete(sid2)
    assert mgr.current_id == sid1
    assert len(mgr.list()) == 1


def test_delete_last_auto_creates(tmp_path):
    mgr = SessionManager(make_config(tmp_path))
    _p1, sid1 = mgr.create()
    mgr.delete(sid1)
    assert len(mgr.list()) == 1  # 自动新建了一个空会话
    assert mgr.current is not None


def test_reset_keeps_session(tmp_path):
    mgr = SessionManager(make_config(tmp_path))
    _p1, sid1 = mgr.create(name="保留")
    mgr.current._merge_brief({"genre": "都市"})
    mgr.current.reset()
    assert mgr.current.brief["genre"] == ""
    assert os.path.exists(mgr._path(sid1))  # 会话文件仍在
    assert mgr.list()[0]["name"] == "保留"
