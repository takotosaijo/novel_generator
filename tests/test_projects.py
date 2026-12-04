"""项目隔离、修改历史和作品库测试（不调用真实 AI）。"""

import json
import os
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

from project_store import ProjectStore
from web_ui import Handler, PlannerSession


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


def sample_outline(title="测试书"):
    return {
        "title": title,
        "genre": "古言",
        "synopsis": "一句话简介",
        "characters": [],
        "chapters": [
            {
                "chapter_num": 1,
                "title": "起点",
                "summary": "第一章摘要",
                "emotion": "平静",
                "key_events": ["事件一"],
                "suggested_words": 2000,
            },
            {
                "chapter_num": 2,
                "title": "转折",
                "summary": "第二章摘要",
                "emotion": "紧张",
                "key_events": ["事件二"],
                "suggested_words": 2500,
            },
        ],
    }


def test_projects_have_stable_ids_and_independent_state(tmp_path):
    store = ProjectStore(make_config(tmp_path))
    first, first_id = store.create("项目甲")
    second, second_id = store.create("项目乙")
    assert first_id != second_id

    first.brief["title"] = "同名书"
    first.brief["genre"] = "都市"
    first._autosave()
    store.touch(first_id, first)
    second.brief["title"] = "同名书"
    second.brief["genre"] = "科幻"
    second._autosave()
    store.touch(second_id, second)

    store.save_outline(first_id, sample_outline("同名书"))
    other_outline = sample_outline("同名书")
    other_outline["synopsis"] = "另一本书的简介"
    store.save_outline(second_id, other_outline)
    assert store.get_outline(first_id)["genre"] == "古言"
    assert store.get_outline(first_id)["synopsis"] == "一句话简介"
    assert os.path.exists(store.project_dir(first_id))
    assert os.path.exists(store.project_dir(second_id))
    assert store.get_outline(second_id)["synopsis"] == "另一本书的简介"
    assert len(store.list()) == 3  # 包含初始化时自动创建的默认项目
    assert all(
        store._load_meta(project["id"]).get("storage_version") == 2
        for project in store.list()
    )


def test_outline_edit_history_is_per_project_and_revertible(tmp_path):
    store = ProjectStore(make_config(tmp_path))
    _planner, project_id = store.create("大纲项目")
    store.save_outline(project_id, sample_outline())

    chapter = dict(store.get_outline(project_id)["chapters"][0])
    original = chapter["summary"]
    chapter["summary"] = "修改后的第一章摘要"
    store.save_outline_chapter(project_id, 1, chapter)

    records = store.list_outline_history(project_id)
    assert records[0]["chapter_num"] == 1
    assert records[0]["before"]["summary"] == original
    assert records[0]["after"]["summary"] == "修改后的第一章摘要"
    assert store.list_outline_history(store.create("另一个项目")[1]) == []

    store.revert_outline(project_id, records[0]["id"])
    current = store.get_outline(project_id)["chapters"][0]
    assert current["summary"] == original
    assert store.list_outline_history(project_id)[0]["action"] == "revert"


def test_chapter_history_records_sentences_and_reverts_only_them(tmp_path):
    store = ProjectStore(make_config(tmp_path))
    _planner, project_id = store.create("章节项目")
    store.save_outline(project_id, sample_outline())
    store.save_chapter(project_id, 1, "第一句。第二句。第三句。")
    result = store.save_chapter(project_id, 1, "第一句。改过的第二句。第三句。")

    records = store.list_chapter_history(project_id, 1)
    assert records[0]["id"] == result["record_id"]
    assert records[0]["changes"] == [
        {"before": "第二句。", "after": "改过的第二句。"}
    ]
    assert os.path.exists(store.chapter_history_path(project_id))
    assert os.path.exists(store.outline_history_path(project_id))

    reverted = store.revert_chapter(project_id, result["record_id"])
    assert reverted["content"] == "第一句。第二句。第三句。"
    assert store.list_chapter_history(project_id, 1)[0]["action"] == "chapter_revert"


def test_range_generation_validation_and_card_sorting(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    default_id = ps.projects.current_id
    ps.projects.save_outline(default_id, sample_outline())
    invalid = ps.start_range(default_id, 2, 1)
    assert "范围无效" in invalid["error"]
    missing = ps.start_range(default_id, 1, 3)
    assert "不存在第3章" in missing["error"]

    newer_id = ps.create_project()["id"]
    ps.projects.touch(newer_id)
    time.sleep(0.01)
    ps.projects.touch(default_id)
    projects = ps.projects.list()
    assert projects[0]["id"] == default_id


def test_range_task_saves_each_chapter_separately(tmp_path, monkeypatch):
    ps = PlannerSession(make_config(tmp_path))
    project_id = ps.projects.current_id
    outline = sample_outline()
    outline["chapters"].append(
        {
            "chapter_num": 3,
            "title": "收束",
            "summary": "第三章摘要",
            "emotion": "温暖",
            "key_events": [],
            "suggested_words": 2000,
        }
    )
    ps.projects.save_outline(project_id, outline)

    class FakeGenerator:
        def generate_single_chapter(self, chapter_info, update_summary=True, stop_check=None):
            num = chapter_info["chapter_num"]
            ps.projects.save_chapter(project_id, num, f"第{num}章独立正文。")
            return f"chapter-{num}"

    monkeypatch.setattr(
        ps.projects,
        "generator",
        lambda _project_id: FakeGenerator(),
    )
    submitted = ps.start_range(project_id, 2, 3)
    assert submitted["ok"] is True
    assert submitted["count"] == 2
    for _ in range(100):
        task = ps.tasks.get(submitted["task_id"])
        if task["status"] != "running":
            break
        time.sleep(0.01)
    assert task["status"] == "done"
    assert ps.projects.get_chapter(project_id, 2)["content"] == "第2章独立正文。"
    assert ps.projects.get_chapter(project_id, 3)["content"] == "第3章独立正文。"
    files = ps.projects._chapter_files(project_id)
    assert sorted(files) == [2, 3]


def test_works_only_include_projects_with_content_and_export(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    project_id = ps.projects.current_id
    ps.projects.save_outline(project_id, sample_outline("可读作品"))
    assert ps.list_works() == []
    ps.projects.save_chapter(project_id, 1, "这是第一章正文。")
    works = ps.list_works()
    assert len(works) == 1
    assert works[0]["generated_chapter_count"] >= 1

    chapter_export = ps.export(project_id, "chapter", 1, "txt")
    assert os.path.exists(chapter_export["path"])
    with open(chapter_export["path"], encoding="utf-8") as f:
        assert "这是第一章正文" in f.read()

    result = ps.revert_chapter(project_id, "不存在")
    assert "找不到" in result["error"]


def test_sentence_split_uses_punctuation_and_newline():
    split = ProjectStore.split_sentences(
        "第一句。第二句！\n第三句？还有一句；最后……"
    )
    assert split == ["第一句。", "第二句！", "第三句？", "还有一句；", "最后……"]


def test_http_history_and_export_endpoints(tmp_path):
    ps = PlannerSession(make_config(tmp_path))
    project_id = ps.projects.current_id
    ps.projects.save_outline(project_id, sample_outline("HTTP作品"))
    ps.projects.save_chapter(project_id, 1, "原文一句。原文二句。")
    ps.projects.save_chapter(project_id, 1, "修改后一句。原文二句。")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.session = ps
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = f"http://127.0.0.1:{server.server_address[1]}"

    def get_json(path):
        with urllib.request.urlopen(root + path) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        history = get_json(
            f"/api/chapter/history?project_id={project_id}&num=1"
        )
        assert history["records"][0]["changes"] == [
            {"before": "原文一句。", "after": "修改后一句。"}
        ]
        outline = get_json(f"/api/outline?project_id={project_id}")
        assert outline["chapters"][0]["title"] == "起点"
        with urllib.request.urlopen(
            f"{root}/api/export?project_id={project_id}&scope=chapter&num=1&format=txt"
        ) as response:
            body = response.read().decode("utf-8")
            assert "attachment" in response.headers["Content-Disposition"]
        assert "修改后一句" in body
        with urllib.request.urlopen(f"{root}/find_replace.js") as response:
            script = response.read().decode("utf-8")
        assert "NovelFindReplace" in script
        assert "findMatches" in script
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _write_legacy_project(output_dir, title="旧书", sid="legacybook1"):
    sessions = os.path.join(output_dir, ".runtime", "sessions")
    runtime = os.path.join(output_dir, ".runtime", title)
    book = os.path.join(output_dir, title)
    os.makedirs(sessions, exist_ok=True)
    os.makedirs(os.path.join(book, "章节"), exist_ok=True)
    os.makedirs(os.path.join(book, "成品"), exist_ok=True)
    os.makedirs(runtime, exist_ok=True)
    with open(os.path.join(sessions, f"{sid}.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "brief": {
                    "title": title,
                    "genre": "古言",
                    "synopsis": "旧项目简介",
                },
                "history": [{"role": "user", "content": "旧对话"}],
                "meta": {"name": "旧会话"},
            },
            f,
            ensure_ascii=False,
        )
    with open(
        os.path.join(runtime, f"{title}_outline.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(sample_outline(title), f, ensure_ascii=False)
    with open(os.path.join(runtime, "概述1-1.txt"), "w", encoding="utf-8") as f:
        f.write("旧运行摘要")
    with open(
        os.path.join(book, "章节", "第1章_起点.txt"), "w", encoding="utf-8"
    ) as f:
        f.write("第1章  起点\n\n旧正文。\n")
    with open(
        os.path.join(book, "成品", f"{title}_完整版.txt"), "w", encoding="utf-8"
    ) as f:
        f.write("旧完整版")
    return sid


def test_migrate_legacy_storage_copies_files_and_is_idempotent(tmp_path):
    sid = _write_legacy_project(str(tmp_path))
    store = ProjectStore(make_config(tmp_path))
    assert sid in [project["id"] for project in store.list()]

    preview = store.migrate_legacy_storage(dry_run=True)
    assert preview[0]["status"] == "would_migrate"
    assert preview[0]["files_copied"] >= 4
    assert not os.path.exists(os.path.join(store.project_dir(sid), "book"))

    migrated = store.migrate_legacy_storage()
    assert migrated[0]["status"] == "migrated"
    project_book = os.path.join(store.project_dir(sid), "book")
    with open(
        os.path.join(project_book, "章节", "第1章_起点.txt"), encoding="utf-8"
    ) as f:
        assert "旧正文" in f.read()
    assert os.path.exists(
        os.path.join(project_book, "成品", "旧书_完整版.txt")
    )
    assert os.path.exists(
        os.path.join(store.project_dir(sid), "runtime", "概述1-1.txt")
    )
    assert os.path.exists(os.path.join(str(tmp_path), "旧书", "章节", "第1章_起点.txt"))

    meta = store._load_meta(sid)
    assert meta["storage_version"] == 2
    assert meta["workspace_rel"] == os.path.join(".projects", sid, "book")
    assert meta["legacy_source_rel"] == "旧书"
    assert store.migrate_legacy_storage() == []
    reopened = ProjectStore(make_config(tmp_path))
    assert [project["title"] for project in reopened.list()] == ["旧书"]


def test_migrate_legacy_storage_does_not_overwrite_conflicts(tmp_path):
    sid = _write_legacy_project(str(tmp_path), title="冲突书", sid="conflict01")
    store = ProjectStore(make_config(tmp_path))
    target_file = os.path.join(
        store.project_dir(sid), "book", "章节", "第1章_起点.txt"
    )
    os.makedirs(os.path.dirname(target_file), exist_ok=True)
    with open(target_file, "w", encoding="utf-8") as f:
        f.write("新目录中已有的不同内容")

    result = store.migrate_legacy_storage()[0]
    assert result["status"] == "conflict"
    assert "book/章节/第1章_起点.txt" in result["conflicts"]
    with open(target_file, encoding="utf-8") as f:
        assert f.read() == "新目录中已有的不同内容"
    meta = store._load_meta(sid)
    assert meta["workspace_rel"] == "冲突书"
