"""工作台并发与内容管理逻辑测试（不发起真实 API 调用）。"""

import json
import os
import time

from web_ui import PlannerSession, TaskManager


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


def test_same_session_chat_blocked_while_generating(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    sid = ps.manager.current_id
    tid = ps.tasks.submit("outline", "假书", lambda task: time.sleep(5))
    ps._session_task[sid] = tid
    ps._book_tasks["假书"] = tid
    try:
        r = ps.chat("看看要素", sid)
        assert r.get("error") and "正在生成" in r["error"]
    finally:
        ps.tasks.stop(tid)


def test_other_session_chat_works_while_generating(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    sid = ps.manager.current_id
    sid2 = ps.manager.create(name="新会话")[1]
    tid = ps.tasks.submit("outline", "假书", lambda task: time.sleep(5))
    ps._session_task[sid] = tid
    ps._book_tasks["假书"] = tid
    try:
        r = ps.chat("看看要素", sid2)
        assert r.get("action") == "brief"
    finally:
        ps.tasks.stop(tid)


def test_same_book_task_blocked(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    tid = ps.tasks.submit("outline", "假书", lambda task: time.sleep(5))
    ps._book_tasks["假书"] = tid
    try:
        r = ps.start_generate("all", "假书")
        assert r.get("error") and "正在生成" in r["error"]
    finally:
        ps.tasks.stop(tid)


def test_chapter_roundtrip(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    book = "测试书"
    chapters_dir = os.path.join(str(tmp_path), book, "章节")
    os.makedirs(chapters_dir, exist_ok=True)
    path = os.path.join(chapters_dir, "第1章_标题.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("第1章  标题\n\n正文内容。\n")

    g = ps.get_chapter(book, 1)
    assert g["num"] == 1
    assert g["content"] == "正文内容。"

    r = ps.save_chapter(book, 1, "修改后的正文内容。")
    assert r.get("ok")
    with open(path, encoding="utf-8") as f:
        saved = f.read()
    assert saved.startswith("第1章  标题")
    assert "修改后的正文内容" in saved


def test_list_outlines_and_books(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    book = "测试书"
    runtime = os.path.join(str(tmp_path), ".runtime", book)
    os.makedirs(runtime, exist_ok=True)
    with open(os.path.join(runtime, f"{book}_outline.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "title": "测试书",
                "genre": "古言",
                "synopsis": "梗概",
                "chapters": [{"chapter_num": 1, "title": "第一章"}],
            },
            f,
            ensure_ascii=False,
        )
    outlines = ps.list_outlines()
    assert any(o["title"] == "测试书" and o["chapters"] == 1 for o in outlines)

    chapters_dir = os.path.join(str(tmp_path), book, "章节")
    os.makedirs(chapters_dir, exist_ok=True)
    with open(os.path.join(chapters_dir, "第1章_标题.txt"), "w", encoding="utf-8") as f:
        f.write("第1章  标题\n\n正文\n")
    books = ps.list_books()
    assert any(b["title"] == book and b["chapter_count"] == 1 for b in books)
    detail = ps.book_detail(book)
    assert len(detail["chapters"]) == 1
    assert detail["has_outline"] is True


def test_tasks_sorted_newest_first(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    first = ps.tasks.submit("outline", "书A", lambda task: None)
    second = ps.tasks.submit("all", "书B", lambda task: None)
    third = ps.tasks.submit("merge", "书C", lambda task: None)
    ids = [t["id"] for t in ps.tasks.list()]
    assert ids == [third, second, first]


def test_tasks_persisted_and_interrupted_on_reload(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    tid = ps.tasks.submit("outline", "书A", lambda task: time.sleep(10))
    store = os.path.join(str(tmp_path), ".runtime", "tasks.json")
    assert os.path.exists(store)

    # 模拟服务重启：同一存储路径加载历史任务，running 应标记为中断
    tm2 = TaskManager(store_path=store)
    tasks = tm2.list()
    assert len(tasks) == 1
    assert tasks[0]["id"] == tid
    assert tasks[0]["status"] == "error"
    assert "重启" in tasks[0]["error"]
    ps.tasks.stop(tid)
