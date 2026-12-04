"""generator 模块辅助函数单元测试（不发起真实 API 调用）。"""

import json
import os

import pytest

from ai_client import AIClientError, GenerationResult
from generator import NovelGenerator


def make_gen():
    config = {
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
        "novel": {
            "min_words_per_chapter": 100,
            "max_words_per_chapter": 200,
            "auto_expand": False,
        },
        "output": {"directory": "/tmp", "format": "txt", "separator": True},
    }
    return NovelGenerator(config)


class TestNormalizeChapters:
    def test_renumbers_out_of_order(self):
        gen = make_gen()
        chapters = [
            {"chapter_num": 5, "title": "第五章"},
            {"chapter_num": 2, "title": "第二章"},
        ]
        result = gen._normalize_chapters(chapters, renumber=True)
        assert [c["chapter_num"] for c in result] == [1, 2]

    def test_renumbers_duplicates(self):
        gen = make_gen()
        chapters = [
            {"chapter_num": 1, "title": "一"},
            {"chapter_num": 1, "title": "二"},
            {"chapter_num": 1, "title": "三"},
        ]
        result = gen._normalize_chapters(chapters, renumber=True)
        assert [c["chapter_num"] for c in result] == [1, 2, 3]

    def test_fills_missing_title(self):
        gen = make_gen()
        result = gen._normalize_chapters([{"chapter_num": 1}], renumber=True)
        assert result[0]["title"] == "未命名"

    def test_empty(self):
        gen = make_gen()
        assert gen._normalize_chapters([], renumber=True) == []


class TestToChineseNum:
    def test_basic(self):
        gen = make_gen()
        assert gen._to_chinese_num(1) == "一"
        assert gen._to_chinese_num(10) == "十"
        assert gen._to_chinese_num(11) == "十一"
        assert gen._to_chinese_num(20) == "二十"
        assert gen._to_chinese_num(23) == "二十三"
        assert gen._to_chinese_num(50) == "五十"

    def test_hundreds(self):
        gen = make_gen()
        assert gen._to_chinese_num(99) == "九十九"
        assert gen._to_chinese_num(100) == "一百"
        assert gen._to_chinese_num(101) == "一百零一"
        assert gen._to_chinese_num(110) == "一百一十"
        assert gen._to_chinese_num(115) == "一百一十五"
        assert gen._to_chinese_num(200) == "二百"
        assert gen._to_chinese_num(999) == "九百九十九"
        # 超出 999 时安全回退为阿拉伯数字，不再抛异常
        assert gen._to_chinese_num(1000) == "1000"

    def test_invalid(self):
        gen = make_gen()
        assert gen._to_chinese_num(0) == ""
        assert gen._to_chinese_num(-3) == ""


class TestStripLeadingTitle:
    def test_removes_numeric_title(self):
        gen = make_gen()
        content = "第1章  游戏里的模范夫妻\n\n正文开始……"
        result = gen._strip_leading_title(content, 1, "游戏里的模范夫妻")
        assert result == "正文开始……"

    def test_removes_markdown_title(self):
        gen = make_gen()
        content = "# 第一章 游戏里的模范夫妻\n正文……"
        result = gen._strip_leading_title(content, 1, "游戏里的模范夫妻")
        assert result == "正文……"

    def test_keeps_normal_content(self):
        gen = make_gen()
        content = "三月的虚拟桃林漫天飞瓣……"
        result = gen._strip_leading_title(content, 1, "游戏里的模范夫妻")
        assert result == content


class TestInsertBeforeLastParagraph:
    def test_inserts_before_ending(self):
        gen = make_gen()
        content = "开头段落。\n\n中段内容。\n\n结尾收束。"
        result = gen._insert_before_last_paragraph(content, "补充细节。")
        assert "补充细节。" in result
        assert result.rstrip().endswith("结尾收束。")
        assert result.index("补充细节。") < result.index("结尾收束。")

    def test_no_paragraph_breaks(self):
        gen = make_gen()
        content = "只有一段话"
        result = gen._insert_before_last_paragraph(content, "补充。")
        assert "补充。" in result


class TestParseCharacterInput:
    def test_full_format(self):
        gen = make_gen()
        result = gen._parse_character_input(["张三|主角|大学生", "李四|配角"])
        assert result == [
            {"name": "张三", "role": "主角", "description": "大学生"},
            {"name": "李四", "role": "配角", "description": ""},
        ]

    def test_dict_passthrough(self):
        gen = make_gen()
        item = {"name": "王五", "role": "反派", "description": "x"}
        assert gen._parse_character_input([item]) == [item]


class TestChapterFilename:
    def test_sanitizes_title(self):
        gen = make_gen()
        name = gen._chapter_filename(3, "他的/秘密：不*可告人?")
        assert name.startswith("第3章_")
        assert "/" not in name
        assert ":" not in name
        assert "*" not in name


class TestSaveNovel:
    def _gen(self, tmp_path, fmt):
        config = {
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
            "novel": {
                "min_words_per_chapter": 100,
                "max_words_per_chapter": 200,
                "auto_expand": False,
            },
            "output": {"directory": str(tmp_path), "format": fmt, "separator": True},
        }
        gen = NovelGenerator(config)
        gen.title = "测试书"
        gen.genre = "测试"
        gen.synopsis = "这是一本测试小说"
        gen.characters = [{"name": "阿明", "role": "主角", "description": "测试人物"}]
        gen.chapters = [
            {"chapter_num": 1, "title": "开始", "content": "第一章正文内容……"},
            {"chapter_num": 2, "title": "结束", "content": "第二章正文内容……"},
        ]
        return gen

    def test_save_txt(self, tmp_path):
        gen = self._gen(tmp_path, "txt")
        path = gen.save_novel(str(tmp_path))
        assert os.path.exists(path)
        assert path.endswith(os.path.join("成品", "测试书_完整版.txt"))
        text = open(path, encoding="utf-8").read()
        assert "测试书" in text
        assert "第一章正文内容" in text
        assert "第二章正文内容" in text
        assert "阿明" in text

        # 作品设定文档一并生成
        settings = os.path.join(str(tmp_path), "成品", "测试书_作品设定.txt")
        assert os.path.exists(settings)
        settings_text = open(settings, encoding="utf-8").read()
        assert "【主要人物】" in settings_text
        assert "【章节大纲】" in settings_text
        assert "阿明" in settings_text

    def test_save_md(self, tmp_path):
        gen = self._gen(tmp_path, "md")
        path = gen.save_novel(str(tmp_path))
        assert os.path.exists(path)
        assert path.endswith(os.path.join("成品", "测试书_完整版.md"))
        text = open(path, encoding="utf-8").read()
        assert "# 《测试书》" in text
        assert "## 第2章  结束" in text

    def test_save_docx(self, tmp_path):
        gen = self._gen(tmp_path, "docx")
        path = gen.save_novel(str(tmp_path))
        assert os.path.exists(path)
        assert path.endswith(os.path.join("成品", "测试书_完整版.docx"))
        # docx 本质是 zip 压缩包
        with open(path, "rb") as f:
            assert f.read(2) == b"PK"


class TestDirectoryLayout:
    def test_three_directories(self, tmp_path):
        config = {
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
            "novel": {
                "min_words_per_chapter": 100,
                "max_words_per_chapter": 200,
                "auto_expand": False,
            },
            "output": {"directory": str(tmp_path), "format": "txt", "separator": True},
        }
        gen = NovelGenerator(config)
        gen.title = "测试书"
        gen.novel_dir = os.path.join(str(tmp_path), "测试书")

        assert gen._final_dir() == os.path.join(str(tmp_path), "测试书", "成品")
        assert gen._chapters_dir() == os.path.join(str(tmp_path), "测试书", "章节")
        assert gen._runtime_dir() == os.path.join(str(tmp_path), ".runtime", "测试书")
        assert gen.progress_path == os.path.join(str(tmp_path), ".runtime", "测试书", "进度.json")


class TestOutlineBatchAutoSplit:
    """大纲分批生成时，JSON 反复解析失败应自动拆半重试，而不是整本报废。"""

    def test_splits_wide_batch_into_halves(self, monkeypatch):
        gen = make_gen()
        calls = []

        def fake_parse(system, user, label, stop_check=None):
            calls.append(label)
            if label == "第1-12章大纲":
                raise AIClientError("连续 3 次 JSON 解析失败: 测试")
            start = int(label.split("第")[1].split("-")[0])
            end = int(label.split("-")[1].split("章")[0])
            return {
                "title": "测试书",
                "genre": "测试",
                "synopsis": "测试梗概",
                "chapters": [
                    {"chapter_num": n, "title": f"第{n}章", "summary": "内容"}
                    for n in range(start, end + 1)
                ],
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        outline = gen.generate_outline(
            title="测试书", genre="测试", synopsis="梗概", num_chapters=12, characters=[]
        )
        assert len(outline["chapters"]) == 12
        assert calls[0] == "第1-12章大纲"
        assert "第1-6章大纲" in calls and "第7-12章大纲" in calls

    def test_recursively_splits_until_small_batch_succeeds(self, monkeypatch):
        gen = make_gen()
        calls = []

        def fake_parse(system, user, label, stop_check=None):
            calls.append(label)
            start = int(label.split("第")[1].split("-")[0])
            end = int(label.split("-")[1].split("章")[0])
            if end - start + 1 >= 4:
                raise AIClientError("解析失败")
            return {
                "chapters": [
                    {"chapter_num": n, "title": f"第{n}章", "summary": "内容"}
                    for n in range(start, end + 1)
                ]
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        outline = gen.generate_outline(
            title="测试书", genre="测试", synopsis="梗概", num_chapters=5, characters=[]
        )
        assert len(outline["chapters"]) == 5
        assert "第1-3章大纲" in calls and "第4-5章大纲" in calls

    def test_batch_prompt_includes_volumes_rules_world_ending(self, monkeypatch):
        gen = make_gen()
        captured = {}

        def fake_parse(system, user, label, stop_check=None):
            captured["system"] = system
            captured["user"] = user
            return {
                "chapters": [
                    {"chapter_num": 1, "title": "第一章", "summary": "内容"}
                ]
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        gen._generate_outline_batch(
            start_ch=1,
            end_ch=1,
            title="测试书",
            genre="古言",
            synopsis="梗概",
            character_text="",
            style="文雅",
            audience="都市女性读者",
            language="中文",
            all_chapters=[],
            volumes=[
                {
                    "name": "第一卷·初入江湖",
                    "chapters": "1-10",
                    "summary": "主角入世历练",
                }
            ],
            rules=["双洁", "第10章左右有转折"],
            world="架空古代",
            ending="大团圆",
            notes=["主角姓林", "想要一场雨夜告白戏"],
        )
        assert "【分卷规划】" in captured["user"]
        assert "第一卷·初入江湖" in captured["user"]
        assert "1-10" in captured["user"]
        assert "【作者要求】" in captured["user"]
        assert "双洁" in captured["user"]
        assert "【世界观设定】" in captured["user"]
        assert "架空古代" in captured["user"]
        assert "【结局倾向】" in captured["user"]
        assert "大团圆" in captured["user"]
        assert "【重要事项】" in captured["user"]
        assert "主角姓林" in captured["user"]
        assert "雨夜告白戏" in captured["user"]
        assert "目标读者：都市女性读者" in captured["system"]


class TestChapterWordLimit:
    def test_prompt_has_hard_upper_bound(self, monkeypatch):
        gen = make_gen()
        captured = {}

        def fake_generate(system, user, max_tokens=None):
            captured["system"] = system
            captured["user"] = user
            return GenerationResult(text="正文内容。", finish_reason="stop")

        monkeypatch.setattr(gen.ai, "generate", fake_generate)
        gen.title = "测试书"
        gen.genre = "古言"
        gen.synopsis = "梗概"
        gen.characters = []
        gen.generate_chapter(
            {
                "chapter_num": 1,
                "title": "第一章",
                "summary": "内容",
                "suggested_words": 2500,
            }
        )
        # 系统提示词里必须出现明确的上限
        assert "最多不要超过" in captured["system"]
        assert "宁可精炼" in captured["system"]
        # 番茄平台质量红线必须写入提示词
        assert "质量红线" in captured["system"]
        assert "梗概式写作" in captured["system"]
        assert "Markdown" in captured["system"]
        # 用户提示词末尾同样带上限
        assert "控制在" in captured["user"]
        assert "字以内" in captured["user"]
        assert "不要复述或逐条转述大纲" in captured["user"]

    def test_hard_max_uses_configured_maximum(self):
        gen = make_gen()
        gen.novel_config = {"min_words_per_chapter": 2000, "max_words_per_chapter": 3000}
        min_words, max_words, target, hard_max = gen._word_bounds(2500)
        assert (min_words, max_words, target, hard_max) == (2000, 3000, 2500, 3000)

    def test_prev_chapter_full_text_in_prompt(self, monkeypatch):
        gen = make_gen()
        captured = {}

        def fake_generate(system, user, max_tokens=None):
            captured["user"] = user
            return GenerationResult(text="正文内容。", finish_reason="stop")

        monkeypatch.setattr(gen.ai, "generate", fake_generate)
        gen.title = "测试书"
        gen.genre = "古言"
        gen.synopsis = "梗概"
        gen.characters = []
        prev = "上一章结尾的完整原文，包含最后的对话和场景描写……"
        gen.generate_chapter(
            {
                "chapter_num": 2,
                "title": "第二章",
                "summary": "内容",
                "suggested_words": 2000,
            },
            prev_summary="前文概述",
            prev_chapter=prev,
        )
        assert "【上一章原文（衔接参考）】" in captured["user"]
        assert prev in captured["user"]
        # 必须包含「自己判断是否无缝衔接」的说明
        assert "【衔接说明】" in captured["user"]
        assert "请自行判断" in captured["user"]

    def test_no_prev_chapter_no_extra_context(self, monkeypatch):
        gen = make_gen()
        captured = {}

        def fake_generate(system, user, max_tokens=None):
            captured["user"] = user
            return GenerationResult(text="正文内容。", finish_reason="stop")

        monkeypatch.setattr(gen.ai, "generate", fake_generate)
        gen.title = "测试书"
        gen.genre = "古言"
        gen.synopsis = "梗概"
        gen.characters = []
        gen.generate_chapter(
            {"chapter_num": 1, "title": "第一章", "summary": "内容", "suggested_words": 2000}
        )
        assert "【上一章原文（衔接参考）】" not in captured["user"]
        assert "【衔接说明】" not in captured["user"]


class TestParseBatchJson:
    def test_retries_when_chapters_missing(self, monkeypatch):
        gen = make_gen()
        calls = []

        def fake_parse(system, user, label, stop_check=None):
            calls.append(user)
            if len(calls) == 1:
                return {"chapters": [{"chapter_num": 1, "title": "t1"}]}
            return {
                "chapters": [
                    {"chapter_num": n, "title": f"t{n}"} for n in range(1, 13)
                ]
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        parsed = gen._parse_batch_json("sys", "user", 1, 12, None)
        assert len(parsed["chapters"]) == 12
        assert len(calls) == 2
        assert "缺少章节" in calls[1]

    def test_complete_batch_no_retry(self, monkeypatch):
        gen = make_gen()
        calls = []

        def fake_parse(system, user, label, stop_check=None):
            calls.append(user)
            return {
                "chapters": [
                    {"chapter_num": n, "title": f"t{n}"} for n in range(1, 13)
                ]
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        parsed = gen._parse_batch_json("sys", "user", 1, 12, None)
        assert len(parsed["chapters"]) == 12
        assert len(calls) == 1

    def test_raises_when_still_incomplete_after_retries(self, monkeypatch):
        gen = make_gen()
        calls = []

        def fake_parse(system, user, label, stop_check=None):
            calls.append(user)
            return {"chapters": [{"chapter_num": 1, "title": "t1"}]}

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        with pytest.raises(AIClientError):
            gen._parse_batch_json("sys", "user", 1, 12, None)
        assert len(calls) == 3


class TestOutlineStyle:
    def test_outline_saves_style(self, monkeypatch):
        gen = make_gen()

        def fake_parse(system, user, label, stop_check=None):
            return {
                "chapters": [
                    {"chapter_num": 1, "title": "第一章", "summary": "内容"}
                ]
            }

        monkeypatch.setattr(gen, "_ai_parse_json", fake_parse)
        outline = gen.generate_outline(
            title="测试书",
            genre="测试",
            synopsis="梗概",
            num_chapters=1,
            style="对话定下的风格",
            audience="年轻女性读者",
        )
        assert outline["style"] == "对话定下的风格"
        assert outline["audience"] == "年轻女性读者"

    def test_chapter_uses_outline_style(self, monkeypatch, tmp_path):
        gen = make_gen()
        gen.novel_config["style"] = "配置文件风格"
        outline = {
            "title": "测试书",
            "genre": "古言",
            "synopsis": "梗概",
            "style": "对话定下的风格",
            "audience": "年轻女性读者",
            "chapters": [
                {"chapter_num": 1, "title": "第一章", "summary": "内容", "suggested_words": 2000}
            ],
        }
        path = os.path.join(str(tmp_path), "outline.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(outline, f, ensure_ascii=False)
        gen.load_outline(path)
        captured = {}

        def fake_generate(system, user, max_tokens=None):
            captured["system"] = system
            return GenerationResult(text="正文内容。", finish_reason="stop")

        monkeypatch.setattr(gen.ai, "generate", fake_generate)
        gen.generate_chapter(
            {"chapter_num": 1, "title": "第一章", "summary": "内容", "suggested_words": 2000}
        )
        assert "对话定下的风格" in captured["system"]
        assert "年轻女性读者" in captured["system"]
        assert "配置文件风格" not in captured["system"]

    def test_missing_outline_style_does_not_use_config_style(self, monkeypatch, tmp_path):
        gen = make_gen()
        gen.novel_config["style"] = "配置文件风格"
        outline = {
            "title": "测试书",
            "genre": "古言",
            "synopsis": "梗概",
            "chapters": [
                {"chapter_num": 1, "title": "第一章", "summary": "内容", "suggested_words": 2000}
            ],
        }
        path = os.path.join(str(tmp_path), "outline.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(outline, f, ensure_ascii=False)
        gen.load_outline(path)
        captured = {}

        def fake_generate(system, user, max_tokens=None):
            captured["system"] = system
            return GenerationResult(text="正文内容。", finish_reason="stop")

        monkeypatch.setattr(gen.ai, "generate", fake_generate)
        gen.generate_chapter(
            {"chapter_num": 1, "title": "第一章", "summary": "内容", "suggested_words": 2000}
        )
        assert "配置文件风格" not in captured["system"]
        assert "- 风格要求：" not in captured["system"]
