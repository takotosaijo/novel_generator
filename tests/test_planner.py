"""planner 模块单元测试（不发起真实 API 调用）。"""

import json
from types import SimpleNamespace

from planner import OutlinePlanner


def make_planner():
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
        "novel": {"min_words_per_chapter": 100, "max_words_per_chapter": 200},
        "output": {"directory": "/tmp", "format": "txt", "separator": True},
    }
    return OutlinePlanner(config, platform_guide="测试指南", draft_path="")


class TestReadyCheck:
    def test_not_ready_initially(self):
        assert make_planner().ready is False

    def test_ready_when_genre_and_synopsis(self):
        planner = make_planner()
        planner._merge_brief({"genre": "古言重生", "synopsis": "女主重生复仇"})
        assert planner._check_ready() is True


class TestMergeBrief:
    def test_updates_only_filled_fields(self):
        planner = make_planner()
        planner.brief["title"] = "旧书名"
        planner._merge_brief({"genre": "都市战神", "title": "", "chapter_count": 80})
        assert planner.brief["genre"] == "都市战神"
        assert planner.brief["title"] == "旧书名"  # 空值不覆盖
        assert planner.brief["chapter_count"] == 80

    def test_characters_cleaned(self):
        planner = make_planner()
        planner._merge_brief(
            {
                "characters": [
                    {"name": " 林越 ", "role": "主角", "description": " 飞船驾驶员 "},
                    {"name": "", "role": "x", "description": "y"},
                    "不是字典",
                ]
            }
        )
        assert planner.brief["characters"] == [
            {"name": "林越", "role": "主角", "description": "飞船驾驶员"}
        ]

    def test_chapter_count_limits(self):
        planner = make_planner()
        planner._merge_brief({"chapter_count": 99999})
        assert planner.brief["chapter_count"] == 50  # 超范围不生效

    def test_volumes_rules_world_ending(self):
        planner = make_planner()
        planner._merge_brief(
            {
                "volumes": [
                    {
                        "name": "第一卷·中路不是工具人",
                        "chapters": "1-12",
                        "summary": "苏锦穿越立威",
                    },
                    {"name": "", "chapters": "x", "summary": "无效项"},
                    "不是字典",
                ],
                "rules": ["双洁", " 第60章安排生子 ", "", "  "],
                "world": "都市异能 × 王者荣耀电竞穿越",
                "ending": "中路封神，昭君成为版本答案",
                "notes": ["主角姓林", " 想要一场雨夜告白戏 ", ""],
            }
        )
        assert planner.brief["volumes"] == [
            {
                "name": "第一卷·中路不是工具人",
                "chapters": "1-12",
                "summary": "苏锦穿越立威",
            }
        ]
        assert planner.brief["rules"] == ["双洁", "第60章安排生子"]
        assert planner.brief["world"] == "都市异能 × 王者荣耀电竞穿越"
        assert planner.brief["ending"] == "中路封神，昭君成为版本答案"
        assert planner.brief["notes"] == ["主角姓林", "想要一场雨夜告白戏"]

    def test_empty_values_do_not_clear_existing(self):
        planner = make_planner()
        planner.brief["volumes"] = [{"name": "第一卷", "chapters": "1-10", "summary": "旧"}]
        planner.brief["rules"] = ["旧要求"]
        planner.brief["world"] = "旧世界观"
        planner.brief["notes"] = ["旧事项"]
        planner._merge_brief({"volumes": [], "rules": [], "world": "", "ending": "", "notes": []})
        assert planner.brief["volumes"] == [{"name": "第一卷", "chapters": "1-10", "summary": "旧"}]
        assert planner.brief["rules"] == ["旧要求"]
        assert planner.brief["world"] == "旧世界观"
        assert planner.brief["ending"] == ""
        assert planner.brief["notes"] == ["旧事项"]


class TestSplitReply:
    def test_fenced_json_at_end(self):
        reply = '好的，我们聊古言重生。\n\n```json\n{"genre": "古言重生"}\n```'
        natural, json_part = OutlinePlanner._split_reply(reply)
        assert "古言重生" in natural
        assert json.loads(json_part) == {"genre": "古言重生"}

    def test_plain_json_at_end(self):
        reply = '好的。\n{"genre": "都市"}\n'
        natural, json_part = OutlinePlanner._split_reply(reply)
        assert json.loads(json_part)["genre"] == "都市"

    def test_no_json(self):
        natural, json_part = OutlinePlanner._split_reply("只有一句话")
        assert json_part is None
        assert natural == "只有一句话"

    def test_prose_with_braces_is_kept(self):
        reply = '第一段：{这是花括号，不是JSON}\n\n```json\n{"genre": "都市"}\n```'
        natural, json_part = OutlinePlanner._split_reply(reply)
        assert "第一段：{这是花括号，不是JSON}" in natural
        assert json.loads(json_part)["genre"] == "都市"


class TestCallAndUpdateKeepsContent:
    """JSON 解析失败触发重试时，第一次回复的内容不能被丢弃。"""

    def test_first_reply_content_preserved(self, monkeypatch):
        planner = make_planner()
        calls = []

        def fake_chat(messages):
            calls.append(messages)
            if len(calls) == 1:
                # 第一次：正文内容很丰富，但末尾 JSON 是坏的
                return SimpleNamespace(
                    text=(
                        "这是第一次回复的重要正文，包含四大虐点根源。\n\n"
                        "```json\n{\"genre\": \"虐恋BE言情\", \"rules\": }"
                    ),
                    prompt_tokens=10,
                    completion_tokens=20,
                )
            # 第二次：道歉并补上正确 JSON
            return SimpleNamespace(
                text=(
                    "抱歉，刚才漏了JSON，补上。\n\n"
                    "```json\n{\"genre\": \"虐恋BE言情\", \"rules\": [\"不要为虐而虐\"]}\n```"
                ),
                prompt_tokens=10,
                completion_tokens=20,
            )

        monkeypatch.setattr(planner.ai, "chat", fake_chat)
        reply, brief_ok = planner._call_and_update()
        assert brief_ok is True
        # 第一次的正文没有被丢掉
        assert "这是第一次回复的重要正文" in reply
        assert "四大虐点根源" in reply
        # 第二次的补充也展示出来了
        assert "抱歉" in reply
        # 要素已更新
        assert planner.brief["genre"] == "虐恋BE言情"
        assert planner.brief["rules"] == ["不要为虐而虐"]
        # 历史里同样保留完整内容
        assert "这是第一次回复的重要正文" in planner.history[-1]["content"]


class TestDetectCommand:
    def test_start_variants(self):
        planner = make_planner()
        assert planner._detect_command("开始生成大纲") == "start"
        assert planner._detect_command("我觉得可以开工了") == "start"

    def test_reset_brief_quit(self):
        planner = make_planner()
        assert planner._detect_command("重新开始") == "reset"
        assert planner._detect_command("看看要素") == "brief"
        assert planner._detect_command("退出") == "quit"
        assert planner._detect_command("我想写一本古言") == ""

    def test_command_handled_without_ai(self):
        planner = make_planner()
        result = planner.respond("看看要素")
        assert result["action"] == "brief"
        assert "当前企划要素" in result["reply"]
        assert planner.stats["calls"] == 0  # 未调用模型

    def test_reset_command(self):
        planner = make_planner()
        planner.brief["genre"] = "古言"
        result = planner.respond("重来")
        assert result["action"] == "reset"
        assert planner.brief["genre"] == ""


class TestPickTitle:
    def test_picks_from_candidates(self):
        assert OutlinePlanner._pick_title("候选：《重生》/《逆袭》/《归来》") == "重生"
        assert OutlinePlanner._pick_title("《甲》/《乙》") == "甲"
        assert OutlinePlanner._pick_title("重生 / 逆袭") == "重生"
        assert OutlinePlanner._pick_title("直接定的书名") == "直接定的书名"
        assert OutlinePlanner._pick_title("") == ""
