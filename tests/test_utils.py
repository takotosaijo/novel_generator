"""utils 模块单元测试。"""

import os

import pytest

from utils import count_chars, extract_json, find_json_object, find_outline_files, sanitize_filename


class TestExtractJson:
    def test_plain_json(self):
        assert extract_json('{"a": 1}') == {"a": 1}

    def test_json_with_prose_around(self):
        text = '好的，以下是结果：\n{"a": 1, "b": [1, 2]}\n希望对你有帮助！'
        assert extract_json(text) == {"a": 1, "b": [1, 2]}

    def test_fenced_json(self):
        text = "```json\n{\"chapters\": []}\n```"
        assert extract_json(text) == {"chapters": []}

    def test_fenced_json_with_language_hint(self):
        text = "```json\n{\"x\": 2}\n```"
        assert extract_json(text) == {"x": 2}

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            extract_json("")

    def test_no_json_raises(self):
        with pytest.raises(ValueError):
            extract_json("这里没有任何 JSON")

    def test_invalid_json_raises(self):
        with pytest.raises(ValueError):
            extract_json("{\"a\": }")

    def test_prose_with_braces_is_kept(self):
        text = '第一段正文：{这不是JSON}\n后面才是：{"genre": "都市"}'
        assert extract_json(text) == {"genre": "都市"}

    def test_picks_rightmost_valid_json(self):
        text = '示例 {"x": 1} 真正的 {"y": 2}'
        assert extract_json(text) == {"y": 2}

    def test_find_json_object_returns_span(self):
        text = '前言 {"a": 1} 后记'
        obj, start, end = find_json_object(text)
        assert obj == {"a": 1}
        assert text[start:end] == '{"a": 1}'

    def test_nested_json_returns_outer_object(self):
        # 嵌套 JSON 必须返回最外层对象，而不是最内层的最后一个对象
        text = '{"chapters": [{"chapter_num": 1, "title": "t1"}, {"chapter_num": 2, "title": "t2"}]}'
        obj = extract_json(text)
        assert "chapters" in obj
        assert len(obj["chapters"]) == 2

    def test_nested_json_with_prose_around(self):
        text = '这是正文：{"chapters": [{"n": 1}, {"n": 2}]}\n希望对你有帮助！'
        obj = extract_json(text)
        assert len(obj["chapters"]) == 2


class TestSanitizeFilename:
    def test_strips_book_title_marks(self):
        assert sanitize_filename("《拾页》") == "拾页"

    def test_replaces_illegal_chars(self):
        assert "/" not in sanitize_filename("a/b:c*d?e")
        assert "\\" not in sanitize_filename("a\\b")

    def test_empty_falls_back(self):
        assert sanitize_filename("  《》  ") == "未命名"

    def test_truncates_long(self):
        assert len(sanitize_filename("x" * 100, max_len=20)) == 20


class TestCountChars:
    def test_ignores_whitespace(self):
        assert count_chars("你好，世界！\n\n 第二段 ") == 9

    def test_empty(self):
        assert count_chars("") == 0
        assert count_chars(None) == 0


def test_find_outline_files(tmp_path):
    (tmp_path / "novelA").mkdir()
    (tmp_path / "novelA" / "novelA_outline.json").write_text("{}", encoding="utf-8")
    (tmp_path / "novelB").mkdir()
    (tmp_path / "novelB" / "novelB_outline.json").write_text("{}", encoding="utf-8")
    (tmp_path / "novelB" / "not_outline.txt").write_text("x", encoding="utf-8")

    files = find_outline_files(str(tmp_path))
    assert len(files) == 2
    assert all(os.path.exists(f) for f in files)


def test_find_outline_files_missing_dir():
    assert find_outline_files("/不存在/的/目录") == []
