"""小说自动生成器 - 核心生成模块。

负责大纲生成/导入、章节规划、章节内容生成、递增概述、断点续跑与完整小说导出。
"""

import hashlib
import json
import os
import re

from ai_client import AIClient, AIClientError
from utils import count_chars, extract_json, now_str, pick_outline, sanitize_filename


class TaskStopped(Exception):
    """任务被用户主动停止。"""


class NovelGenerator:
    """小说生成器核心类。"""

    BATCH_SIZE = 12  # 每批生成章节数（适配 token 限制）
    MAX_CONTINUATIONS = 3  # 章节被截断后的最大续写次数
    MAX_PARSE_RETRIES = 2  # JSON 解析失败后提示模型重试的次数
    CONTINUATION_TAIL = 500  # 续写/补写时携带的结尾字数

    # 输出目录结构：output/<书名>/{成品, 章节}，运行过程数据放 output/.runtime/<书名>/
    FINAL_DIR = "成品"
    CHAPTERS_DIR = "章节"
    RUNTIME_DIR = ".runtime"

    def __init__(self, config: dict):
        self.config = config
        self.ai = AIClient(config)
        self.novel_config = config["novel"]
        self.output_config = config["output"]
        self._log = print  # 进度输出通道，网页任务可替换为按任务收集的回调

        # 确保输出目录存在
        self.output_dir = self.output_config["directory"]
        os.makedirs(self.output_dir, exist_ok=True)

        # 小说元数据
        self.title = ""
        self.genre = ""
        self.synopsis = ""
        self.characters = []
        self.outline = []
        self.chapters = []
        self.novel_dir = ""
        self.runtime_dir = ""  # 可显式指定稳定项目运行目录
        self.outline_path = ""
        self.outline_style = ""  # 大纲中记录的本书写作风格（对话里定好的）
        self.outline_audience = ""  # 大纲中记录的本书目标读者

        # 递增概述
        self.cumulative_summary = ""

        # 本次运行统计
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    # =========================================
    # 基础工具
    # =========================================
    def _track(self, result):
        """累计 token 用量与调用次数。"""
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += result.prompt_tokens
        self.stats["completion_tokens"] += result.completion_tokens

    def _reset_stats(self):
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def _print_stats(self, label="本次运行"):
        s = self.stats
        self._log(
            f"  📊 {label}：调用 {s['calls']} 次，"
            f"输入 {s['prompt_tokens']} token，输出 {s['completion_tokens']} token"
        )

    def _ensure_novel_dir(self) -> str:
        """确保小说专属目录存在（标题会做文件系统安全清洗）。"""
        if not self.novel_dir:
            self.novel_dir = os.path.join(self.output_dir, sanitize_filename(self.title))
        os.makedirs(self.novel_dir, exist_ok=True)
        return self.novel_dir

    def _runtime_dir(self) -> str:
        """运行过程数据目录（概述、进度、大纲 JSON），不属于最终产出。"""
        if self.runtime_dir:
            os.makedirs(self.runtime_dir, exist_ok=True)
            return self.runtime_dir
        d = os.path.join(self.output_dir, self.RUNTIME_DIR, sanitize_filename(self.title))
        os.makedirs(d, exist_ok=True)
        return d

    def _final_dir(self) -> str:
        """最终成品目录：完整版小说 + 作品设定文档。"""
        d = os.path.join(self.novel_dir, self.FINAL_DIR)
        os.makedirs(d, exist_ok=True)
        return d

    def _chapters_dir(self) -> str:
        """分章节目录：每章一个文件。"""
        d = os.path.join(self.novel_dir, self.CHAPTERS_DIR)
        os.makedirs(d, exist_ok=True)
        return d

    @property
    def progress_path(self) -> str:
        """断点续跑进度文件路径（运行区）。"""
        return os.path.join(self._runtime_dir(), "进度.json")

    def _chapter_filename(self, chapter_num: int, title: str) -> str:
        return f"第{chapter_num}章_{sanitize_filename(title)}.txt"

    def _outline_signature(self) -> str:
        """大纲内容的指纹，用于判断续跑时大纲是否已变化。"""
        payload = json.dumps(self.outline, ensure_ascii=False, sort_keys=True)
        return hashlib.md5(payload.encode("utf-8")).hexdigest()

    def _save_outline(self, outline: dict, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(outline, f, ensure_ascii=False, indent=2)

    @staticmethod
    def _check_stopped(stop_check):
        """协作式停止检查：stop_check 返回 True 时抛 TaskStopped。"""
        if stop_check and stop_check():
            raise TaskStopped("任务已停止")

    def _ai_parse_json(
        self, system_prompt: str, user_prompt: str, label: str, stop_check=None
    ) -> dict:
        """调用 AI 并解析 JSON，失败时带纠错提示重试。"""
        prompt = user_prompt
        last_error = None
        for attempt in range(self.MAX_PARSE_RETRIES + 1):
            self._check_stopped(stop_check)
            result = self.ai.generate(system_prompt, prompt)
            self._track(result)
            try:
                return extract_json(result.text)
            except Exception as e:  # noqa: BLE001
                last_error = e
                if attempt < self.MAX_PARSE_RETRIES:
                    self._log(f"  ⚠️ {label} JSON 解析失败，将提示模型重新输出（第 {attempt + 1} 次）")
                    if result.truncated:
                        hint = (
                            "你上次的输出因为太长被截断了。这次请只输出 JSON，"
                            "并适当精简 summary 与 key_events，确保完整输出全部章节、不要遗漏。"
                        )
                    else:
                        hint = (
                            "你上次的输出不是合法的 JSON。请只输出一个 JSON 对象，"
                            "不要包含任何解释文字、Markdown 代码块标记或其他内容。"
                        )
                    prompt = prompt + "\n\n【重要】" + hint
        raise AIClientError(
            f"{label} 连续 {self.MAX_PARSE_RETRIES + 1} 次 JSON 解析失败: {last_error}"
        )

    # =========================================
    # 章节规范化
    # =========================================
    def _normalize_chapters(self, chapters: list, renumber: bool = True, expected: int = None) -> list:
        """清理并规范化章节列表：排序、编号连续、数量校验。"""
        cleaned = [
            ch for ch in (chapters or [])
            if isinstance(ch, dict) and (ch.get("title") or ch.get("chapter_num") is not None)
        ]
        if not cleaned:
            return []
        for ch in cleaned:
            ch["title"] = str(ch.get("title", "未命名")).strip() or "未命名"

        def sort_key(ch):
            try:
                return (0, int(ch.get("chapter_num", 0)))
            except (TypeError, ValueError):
                return (1, 0)

        cleaned.sort(key=sort_key)

        if renumber:
            for idx, ch in enumerate(cleaned, 1):
                old = ch.get("chapter_num")
                if old != idx:
                    self._log(f"  🔧 章节号修正：第{old}章 → 第{idx}章")
                ch["chapter_num"] = idx
        else:
            nums = [ch.get("chapter_num") for ch in cleaned]
            if len(set(nums)) != len(nums):
                self._log("  ⚠️ 检测到重复章节号，已自动重新编号，避免文件互相覆盖")
                for idx, ch in enumerate(cleaned, 1):
                    ch["chapter_num"] = idx

        if expected is not None and len(cleaned) != expected:
            self._log(f"  ⚠️ 章节数量与预期不符：期望 {expected} 章，实际 {len(cleaned)} 章")
        return cleaned

    @staticmethod
    def _to_chinese_num(n: int) -> str:
        """把 1-999 的数字转成中文数字（用于识别模型输出的'第一章'）。"""
        digits = "零一二三四五六七八九"
        if not isinstance(n, int) or n <= 0:
            return ""
        if n < 10:
            return digits[n]
        if n < 100:
            tens = "十" if n < 20 else digits[n // 10] + "十"
            ones = n % 10
            return tens + (digits[ones] if ones else "")
        if n < 1000:
            result = digits[n // 100] + "百"
            rest = n % 100
            if rest == 0:
                return result
            if rest < 10:
                return result + "零" + digits[rest]
            # 百位之后十位不省略：110 → 一百一十，而非 一百十
            tens = digits[rest // 10] + "十"
            ones = rest % 10
            return result + tens + (digits[ones] if ones else "")
        return str(n)

    def _strip_leading_title(self, content: str, chapter_num: int, chapter_title: str) -> str:
        """去掉模型输出开头自带的章节标题行，避免与代码写入的标题重复。"""
        lines = (content or "").splitlines()
        if not lines:
            return content
        first = lines[0].strip().lstrip("#").strip()
        if not first:
            return content
        patterns = (f"第{chapter_num}章", f"第{self._to_chinese_num(chapter_num)}章", chapter_title)
        if len(first) <= 40 and any(p and p in first for p in patterns):
            return "\n".join(lines[1:]).strip()
        return content

    # =========================================
    # 1. 生成小说大纲
    # =========================================
    def generate_outline(
        self,
        title: str,
        genre: str,
        synopsis: str,
        num_chapters: int = 10,
        characters: list = None,
        style: str = "",
        audience: str = "",
        volumes: list = None,
        rules: list = None,
        world: str = "",
        ending: str = "",
        notes: list = None,
        stop_check=None,
    ) -> dict:
        """根据用户提供的小说信息生成章节大纲，章节较多时自动分批。"""
        if num_chapters <= 0:
            raise ValueError("章节数量必须大于 0")

        self.title = sanitize_filename(title)
        self.genre = genre or ""
        self.synopsis = synopsis
        self._reset_stats()

        self._log(f"\n📖 正在为《{self.title}》生成 {num_chapters} 章大纲...")

        # 用户手输人物（格式：名字|定位|简介）
        user_characters = self._parse_character_input(characters or [])
        character_text = ""
        if user_characters:
            character_text = "\n主要人物:\n" + "\n".join(
                f"- {c['name']}（{c['role']}）：{c['description']}" for c in user_characters
            )

        style = (style or "").strip()
        audience = (audience or "").strip()
        self.outline_style = style
        self.outline_audience = audience
        language = "中文"

        batches = []
        for start in range(1, num_chapters + 1, self.BATCH_SIZE):
            end = min(start + self.BATCH_SIZE - 1, num_chapters)
            batches.append((start, end))

        if len(batches) > 1:
            self._log(f"  📦 章节较多，将分 {len(batches)} 批生成（每批最多 {self.BATCH_SIZE} 章）")

        all_chapters = []
        characters_data = []
        overall_synopsis = ""

        for batch_idx, (start_ch, end_ch) in enumerate(batches):
            self._check_stopped(stop_check)
            if len(batches) > 1:
                self._log(f"\n  ── 第 {batch_idx + 1}/{len(batches)} 批：第{start_ch}-{end_ch}章 ──")

            parsed = self._generate_outline_batch(
                start_ch,
                end_ch,
                title,
                genre,
                synopsis,
                character_text,
                style,
                audience,
                language,
                all_chapters,
                volumes,
                rules,
                world,
                ending,
                notes,
                stop_check,
            )

            if start_ch == 1:
                characters_data = parsed.get("characters", []) or []
                overall_synopsis = parsed.get("synopsis", "") or ""
            batch_chs = parsed.get("chapters")
            if not isinstance(batch_chs, list):
                batch_chs = []
            all_chapters.extend(batch_chs)
            self._log(f"  ✅ 第{start_ch}-{end_ch}章大纲完成（{len(batch_chs)} 章）")

        if not all_chapters:
            raise AIClientError("大纲生成失败：未能解析出任何章节")

        all_chapters = self._normalize_chapters(all_chapters, renumber=True, expected=num_chapters)
        characters_data = self._merge_characters(user_characters, characters_data)
        self.outline = all_chapters
        self.characters = characters_data

        outline = {
            "title": self.title,
            "genre": self.genre,
            "synopsis": overall_synopsis or synopsis,
            "characters": characters_data,
            "chapters": all_chapters,
            "style": style,
            "audience": audience,
        }

        self.novel_dir = self._ensure_novel_dir()
        self.outline_path = os.path.join(self._runtime_dir(), f"{self.title}_outline.json")
        self._save_outline(outline, self.outline_path)

        self._log(f"\n✅ 大纲生成完成！共 {len(self.outline)} 章")
        self._log(f"💾 大纲已保存到：{self.outline_path}")
        self._print_stats("大纲生成")
        return outline

    def _generate_outline_batch(
        self,
        start_ch: int,
        end_ch: int,
        title: str,
        genre: str,
        synopsis: str,
        character_text: str,
        style: str,
        audience: str,
        language: str,
        all_chapters: list,
        volumes: list = None,
        rules: list = None,
        world: str = "",
        ending: str = "",
        notes: list = None,
        stop_check=None,
    ) -> dict:
        """生成一批章节大纲；JSON 反复解析失败时自动把批次拆半分别重试。

        大批量输出偶尔会被截断或格式出错，拆半后单批输出变小，
        成功率大幅提升，避免整本大纲中途报废。
        """
        batch_count = end_ch - start_ch + 1
        is_first = start_ch == 1
        self._check_stopped(stop_check)

        prev_context = ""
        if all_chapters:
            prev_lines = [
                f"第{ch['chapter_num']}章 {ch['title']}：{ch['summary'][:80]}..."
                for ch in all_chapters
            ]
            prev_context = "\n【前文大纲概要】\n" + "\n".join(prev_lines) + "\n"

        # 企划要点：分卷规划 / 作者要求 / 世界观 / 结局倾向
        plan_parts = []
        if volumes:
            vol_lines = []
            for v in volumes:
                name = str(v.get("name", "")).strip()
                chs = str(v.get("chapters", "")).strip()
                desc = str(v.get("summary", "")).strip()
                if name or desc:
                    range_txt = f"（第{chs}章）" if chs else ""
                    vol_lines.append(f"- {name}{range_txt}：{desc}")
            if vol_lines:
                plan_parts.append("【分卷规划】（每章情节必须归属到对应卷，并推动该卷目标）\n" + "\n".join(vol_lines))
        if rules:
            plan_parts.append("【作者要求】（必须逐条落实到大纲里，不可遗漏）\n" + "\n".join(f"- {r}" for r in rules))
        if world:
            plan_parts.append(f"【世界观设定】\n{world}")
        if ending:
            plan_parts.append(f"【结局倾向】\n{ending}")
        if notes:
            plan_parts.append(
                "【重要事项】（对话中作者强调过的重要内容，写大纲时务必体现，不可遗漏）\n"
                + "\n".join(f"- {n}" for n in notes)
            )
        plan_context = "\n\n".join(plan_parts)
        if plan_context:
            plan_context += "\n"

        style_requirement = f"- 风格要求：{style}\n" if style else ""
        audience_requirement = f"- 目标读者：{audience}\n" if audience else ""
        system_prompt = f"""你是一位经验丰富的小说策划编辑，擅长为{genre}类型小说设计精彩的故事大纲。

要求：
- 使用{language}输出
{style_requirement}{audience_requirement}- 大纲需要有起承转合，情节跌宕起伏
- 每章大纲包含：章节标题、核心事件、情感基调、字数建议
- 注意前后章节的逻辑衔接和伏笔安排
- {"这是第1章，请同时输出人物信息" if is_first else "请延续前文情节，保持连贯"}"""

        # 用 Python 对象构造示例 JSON，避免手工拼引号
        json_template = {
            "chapters": [
                {
                    "chapter_num": start_ch,
                    "title": "章节标题",
                    "summary": "本章核心事件和情节发展（100-200字）",
                    "emotion": "本章情感基调",
                    "key_events": ["事件1", "事件2"],
                    "suggested_words": 2500,
                },
                {
                    "chapter_num": start_ch + 1,
                    "title": "章节标题",
                    "summary": "本章核心事件和情节发展（100-200字）",
                    "emotion": "本章情感基调",
                    "key_events": ["事件1", "事件2"],
                    "suggested_words": 2500,
                },
            ]
        }
        if is_first:
            json_template["title"] = "小说标题"
            json_template["genre"] = "类型"
            json_template["synopsis"] = "一句话总结"
            json_template["characters"] = [
                {"name": "角色名", "role": "主角/配角/反派", "description": "简介"}
            ]
        json_example = json.dumps(json_template, ensure_ascii=False, indent=2)

        user_prompt = f"""请为以下小说生成第{start_ch}章到第{end_ch}章的详细大纲（共{batch_count}章）。

【重要】你必须恰好输出 {batch_count} 个章节对象，chapter_num 必须从 {start_ch} 开始连续递增到 {end_ch}，不能多、不能少。

【小说标题】{title}
【小说类型】{genre}
【故事梗概】{synopsis}
{character_text}
{prev_context}
{plan_context}
请严格按以下 JSON 格式输出（不要输出任何其他文字）：
{json_example}"""

        try:
            return self._parse_batch_json(
                system_prompt, user_prompt, start_ch, end_ch, stop_check
            )
        except AIClientError:
            if end_ch <= start_ch:
                raise
            self._check_stopped(stop_check)
            mid = (start_ch + end_ch) // 2
            self._log(
                f"  📐 第{start_ch}-{end_ch}章连续解析失败，自动拆分为两小批重试："
                f"第{start_ch}-{mid}章、第{mid + 1}-{end_ch}章"
            )
            # 先左后右，保证「前文概要」连贯
            working = list(all_chapters)
            left = self._generate_outline_batch(
                start_ch,
                mid,
                title,
                genre,
                synopsis,
                character_text,
                style,
                audience,
                language,
                working,
                volumes,
                rules,
                world,
                ending,
                notes,
                stop_check,
            )
            working.extend(left.get("chapters", []) or [])
            right = self._generate_outline_batch(
                mid + 1,
                end_ch,
                title,
                genre,
                synopsis,
                character_text,
                style,
                audience,
                language,
                working,
                volumes,
                rules,
                world,
                ending,
                notes,
                stop_check,
            )
            merged = dict(left)
            merged["chapters"] = (left.get("chapters") or []) + (right.get("chapters") or [])
            return merged

    def _parse_batch_json(
        self,
        system_prompt: str,
        user_prompt: str,
        start_ch: int,
        end_ch: int,
        stop_check=None,
    ) -> dict:
        """解析一批章节，并校验章节数量与编号是否完整；缺失时带纠正提示重试。

        模型偶尔会少输出几章，若不校验，最终大纲会缺章。最多纠正 2 次，
        仍不完整则接受现状并告警（由外层 normalize 兜底提示）。
        """
        batch_count = end_ch - start_ch + 1
        prompt = user_prompt
        parsed = None
        for attempt in range(3):
            self._check_stopped(stop_check)
            parsed = self._ai_parse_json(
                system_prompt, prompt, f"第{start_ch}-{end_ch}章大纲", stop_check
            )
            chs = parsed.get("chapters") or []
            nums = set()
            for c in chs:
                if isinstance(c, dict):
                    try:
                        nums.add(int(c.get("chapter_num", -1)))
                    except (TypeError, ValueError):
                        pass
            if len(chs) == batch_count and nums == set(range(start_ch, end_ch + 1)):
                return parsed
            missing = [n for n in range(start_ch, end_ch + 1) if n not in nums]
            if attempt < 2:
                self._log(
                    f"  ⚠️ 第{start_ch}-{end_ch}章只输出 {len(chs)} 章"
                    f"（应为 {batch_count} 章，缺 {missing}），正在提示模型补齐"
                    f"（第 {attempt + 1} 次）"
                )
                prompt = (
                    user_prompt
                    + f"\n\n【重要】你上次只输出了 {len(chs)} 个章节对象，缺少章节 {missing}。"
                    f"请重新输出第{start_ch}章到第{end_ch}章的完整大纲，"
                    f"恰好 {batch_count} 个章节对象，chapter_num 连续递增，不要省略任何一章。"
                )
        # 纠正多次仍不完整：抛错触发外层自动拆分，小批量成功率更高
        got = len(parsed.get("chapters") or []) if parsed else 0
        self._log(
            f"  ⚠️ 第{start_ch}-{end_ch}章连续生成不完整（{got}/{batch_count} 章），"
            f"将自动拆分成更小的批次重试"
        )
        raise AIClientError(
            f"第{start_ch}-{end_ch}章连续生成不完整（{got}/{batch_count} 章）"
        )

    @staticmethod
    def _parse_character_input(characters: list) -> list:
        """把用户输入的 '名字|定位|简介' 字符串解析为结构化人物。"""
        result = []
        for item in characters or []:
            if isinstance(item, dict):
                result.append(item)
                continue
            parts = str(item).split("|")
            if len(parts) == 1:
                name, role, desc = parts[0].strip(), "", ""
            elif len(parts) == 2:
                name, role, desc = parts[0].strip(), parts[1].strip(), ""
            else:
                name, role, desc = parts[0].strip(), parts[1].strip(), "|".join(parts[2:]).strip()
            if name:
                result.append({"name": name, "role": role, "description": desc})
        return result

    @staticmethod
    def _merge_characters(user_chars: list, ai_chars: list) -> list:
        """合并用户手输人物与 AI 提取人物，按名字去重，用户输入优先。"""
        merged = []
        seen = set()
        for chars in (user_chars, ai_chars):
            for c in chars or []:
                name = str(c.get("name", "")).strip()
                if name and name not in seen:
                    merged.append(c)
                    seen.add(name)
        return merged

    # =========================================
    # 1.5 导入用户手写大纲（AI 自动解析）
    # =========================================
    def parse_outline(self, file_path: str) -> dict:
        """读取用户手写大纲文件（任意格式），用 AI 解析为标准结构。"""
        with open(file_path, "r", encoding="utf-8") as f:
            raw_content = f.read()
        if not raw_content.strip():
            raise ValueError("大纲文件为空")

        self._log(f"\n📖 正在分析大纲文件：{file_path}")
        self._log(f"  📄 文件大小：{len(raw_content)} 字")
        self._reset_stats()

        if len(raw_content) > 4000:
            return self._parse_long_outline(raw_content)

        result = self._parse_outline_chunk(raw_content)
        self._print_stats("大纲解析")
        return result

    def _parse_outline_chunk(self, content: str) -> dict:
        """解析一段大纲内容。"""
        system_prompt = """你是一位专业的小说编辑，擅长从各种格式的大纲中提取结构化信息。
用户会给你一份小说大纲，格式不固定（可能是 markdown、纯文本、表格等），你需要分析并提取以下信息：
- 小说标题、类型、简介
- 主要人物列表（名字、定位、简介）
- 章节列表（章节号、标题、核心事件、情感基调）

请严格按指定 JSON 格式输出，不要输出其他文字。"""

        user_prompt = f"""请分析以下大纲内容，提取结构化信息：

{content}

请严格按以下 JSON 格式输出：
{{
  "title": "小说标题",
  "genre": "类型",
  "synopsis": "故事简介（一句话）",
  "characters": [
    {{"name": "角色名", "role": "主角/配角/反派/攻/受", "description": "简介"}}
  ],
  "chapters": [
    {{
      "chapter_num": 1,
      "title": "章节标题",
      "summary": "本章核心事件和情节（100-200字）",
      "emotion": "情感基调",
      "key_events": ["事件1", "事件2"],
      "suggested_words": 2500
    }}
  ]
}}"""

        outline = self._ai_parse_json(system_prompt, user_prompt, "大纲解析")
        self.title = sanitize_filename(outline.get("title", "未命名"))
        self.genre = outline.get("genre", "")
        self.synopsis = outline.get("synopsis", "")
        self.outline = self._normalize_chapters(outline.get("chapters", []), renumber=True)
        self.characters = outline.get("characters", []) or []

        outline["title"] = self.title
        outline["chapters"] = self.outline
        self._save_parsed_outline(outline)

        self._log(f"✅ 大纲解析完成！共 {len(self.outline)} 章，{len(self.characters)} 个人物")
        return outline

    def _parse_long_outline(self, content: str) -> dict:
        """分批解析长篇大纲。"""
        chunks = [content[i : i + 4000] for i in range(0, len(content), 4000)]
        self._log(f"  📦 大纲较长，将分 {len(chunks)} 批解析")

        first_result = self._parse_outline_chunk(chunks[0])
        if not self.outline:
            return first_result

        for idx, chunk in enumerate(chunks[1:], 2):
            self._log(f"  ── 解析第 {idx}/{len(chunks)} 段 ──")
            prev_summary = "\n".join(
                f"第{ch['chapter_num']}章 {ch['title']}" for ch in self.outline
            )
            system_prompt = """你是一位专业的小说编辑。用户会给你大纲的后续部分，请只提取章节信息。
已有章节列表如下（不要重复），请只输出新增章节。"""

            user_prompt = f"""已有章节：
{prev_summary}

请从以下内容中提取新增章节，按 JSON 格式输出：
{chunk}

输出格式：
{{
  "chapters": [
    {{
      "chapter_num": 1,
      "title": "章节标题",
      "summary": "核心事件（100-200字）",
      "emotion": "情感基调",
      "key_events": ["事件1"],
      "suggested_words": 2500
    }}
  ]
}}"""

            parsed = self._ai_parse_json(system_prompt, user_prompt, f"第 {idx} 段大纲")
            new_chapters = parsed.get("chapters", []) or []
            self.outline.extend(new_chapters)
            self._log(f"  ✅ 新增 {len(new_chapters)} 章")

        self.outline = self._normalize_chapters(self.outline, renumber=True)
        outline = {
            "title": self.title,
            "genre": self.genre,
            "synopsis": self.synopsis,
            "characters": self.characters,
            "chapters": self.outline,
        }
        self._save_parsed_outline(outline)

        self._log(f"\n✅ 大纲解析完成！共 {len(self.outline)} 章")
        self._print_stats("大纲解析")
        return outline

    def _save_parsed_outline(self, outline: dict):
        self.novel_dir = self._ensure_novel_dir()
        self.outline_path = os.path.join(self._runtime_dir(), f"{self.title}_outline.json")
        self._save_outline(outline, self.outline_path)
        self._log(f"💾 大纲已保存到：{self.outline_path}")

    # =========================================
    # 2. 生成递增概述
    # =========================================
    def generate_summary(self, chapter_num: int, chapter_content: str) -> str:
        """基于之前的概述 + 新章节内容，生成新的递增概述。"""
        self._log(f"  📝 正在生成概述（第1-{chapter_num}章）...")

        if self.cumulative_summary:
            prev_context = f"""【前文概述（第1-{chapter_num - 1}章）】
{self.cumulative_summary}

"""
        else:
            prev_context = "这是小说的第一章，暂无前文。\n\n"

        system_prompt = f"""你是一位专业的小说编辑，擅长提炼故事内容。
你需要根据前文概述和最新章节内容，生成一份涵盖到目前为止所有章节的综合概述。

要求：
- 语言：中文
- 涵盖所有重要情节转折、人物发展、伏笔和悬念
- 保留关键对话要点和冲突
- 标注尚未解决的悬念和伏笔
- 篇幅：500-800字"""

        # 截取章节内容避免过长（取前 3000 字 + 后 1000 字）
        if len(chapter_content) > 4000:
            content_preview = chapter_content[:3000] + "\n...(中间省略)...\n" + chapter_content[-1000:]
        else:
            content_preview = chapter_content

        user_prompt = f"""{prev_context}【第{chapter_num}章内容】
{content_preview}

请生成涵盖第1-{chapter_num}章的综合概述，包括：
1. 主要人物及其当前状态和关系变化
2. 已发生的关键事件（按时间顺序）
3. 当前故事进展到的关键节点
4. 尚未解决的悬念和伏笔
5. 下一步可能的发展方向

请直接输出概述内容："""

        result = self.ai.generate(system_prompt, user_prompt)
        self._track(result)
        self.cumulative_summary = result.text
        return result.text

    # =========================================
    # 3. 生成单章内容
    # =========================================
    def generate_chapter(
        self,
        chapter_info: dict,
        prev_summary: str = "",
        prev_chapter: str = "",
        stop_check=None,
    ) -> str:
        """根据大纲信息生成单章内容，支持截断续写与字数补足。"""
        self._check_stopped(stop_check)
        chapter_num = chapter_info.get("chapter_num", 0)
        chapter_title = chapter_info.get("title", f"第{chapter_num}章")
        summary = chapter_info.get("summary", "")
        emotion = chapter_info.get("emotion", "")
        key_events = chapter_info.get("key_events", []) or []
        suggested_words = chapter_info.get("suggested_words", 2500)

        # 写作风格只使用本书构思阶段确定并写入大纲的风格。
        style = (self.outline_style or "").strip()
        audience = (self.outline_audience or "").strip()
        language = "中文"
        min_words, max_words, target_words, hard_max = self._word_bounds(suggested_words)

        self._log(f"\n✏️  正在生成第{chapter_num}章：{chapter_title}（目标约 {target_words} 字）")

        character_text = ""
        if self.characters:
            character_text = "\n人物设定：\n" + "\n".join(
                f"- {c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}"
                for c in self.characters
            )

        events_text = "\n".join(f"- {e}" for e in key_events) if key_events else ""

        style_requirement = f"- 风格要求：{style}\n" if style else ""
        audience_requirement = f"- 目标读者：{audience}\n" if audience else ""
        system_prompt = f"""你是一位才华横溢的番茄风长篇网文作家，正在创作一部{self.genre}小说《{self.title}》。

写作要求：
- 使用{language}写作
{style_requirement}{audience_requirement}- 字数要求：目标约 {target_words} 字，请控制在 {min_words}-{hard_max} 字之间，
  最多不要超过 {hard_max} 字；宁可精炼，也不要超字数
- 情感基调：{emotion}
- 使用第三人称叙事
- 注重场景描写、人物对话和心理刻画
- 适当使用修辞手法，增强文学性
- 注意节奏控制，张弛有度
- 只输出章节正文，不要输出章节标题、编号或任何元信息
- 紧密衔接前文情节，保持人物性格和故事逻辑的一致性

【质量红线】（平台明令禁止的行为，必须全部遵守）
- 严禁“梗概式写作”：不要把本章大纲复述、转述成流水账，必须把情节写成具体的场景、动作、对话和内心活动；
  不要出现“本章讲述了”“接下来”“随后”这类转述腔
- 严禁模板化拼接：每章开头和结尾避免重复句式；不要机械地按“场景→对话→心理”的固定套路排布，
  结构要随内容自然变化；不要用同样的句式收尾
- 严禁空洞水文：不要机械罗列时间、动作、对话；每一段都要有信息量，推动情节或塑造人物；
  删除无意义的过渡句和空泛铺垫，节奏紧凑、张弛有度
- 语言平实自然：优先用具体细节和人物对话推进，不要堆砌艰涩概念、空泛形容词或大段抽象议论
- 格式规范：使用规范中文标点（，。！？：“”……），禁止英文半角标点堆叠；
  自然分段、段落长短错落；不得输出任何 Markdown 标记（#、*、- 等）、章节结束语或说明文字
- 保持长篇网文叙事节奏：每章有起承转合，尽量在章末留下让读者想读下去的悬念或钩子，
  但收尾方式要多样，不要每章都用同一种写法"""

        summary_context = ""
        if prev_summary:
            summary_context = f"""【前文概述】
{prev_summary}

"""

        prev_chapter_context = ""
        seamless_hint = ""
        if prev_chapter:
            prev_chapter_context = f"""【上一章原文（衔接参考）】
{prev_chapter}

"""
            seamless_hint = (
                "【衔接说明】\n"
                "请阅读上方“上一章原文”：如果本章情节紧接上一章结尾"
                "（同一场景、同一时间线、同一段对话），请从上一章最后一段自然衔接继续写，"
                "不要重复或改写已有内容；如果本章场景、时间或视角有跳转，"
                "则把上一章当作背景参考即可，自然过渡、不强行接续。请自行判断。\n"
            )

        user_prompt = f"""请根据以下信息创作第{chapter_num}章的内容：

{summary_context}{prev_chapter_context}{seamless_hint}【本章大纲】{summary}
【核心事件】
{events_text}
{character_text}
【小说背景】{self.synopsis}

请把【本章大纲】和【核心事件】写成有画面感、有血肉的具体正文，不要复述或逐条转述大纲。
请直接输出章节正文内容（目标约 {target_words} 字，控制在 {hard_max} 字以内）："""

        result = self.ai.generate(system_prompt, user_prompt)
        self._track(result)
        content = self._strip_leading_title(result.text, chapter_num, chapter_title)

        if result.truncated:
            self._log(f"  ⚠️ 第{chapter_num}章输出达到 token 上限，自动续写...")
            content = self._continue_chapter(chapter_info, content)

        if self.novel_config.get("auto_expand", True):
            content = self._expand_chapter(chapter_info, content, min_words)

        final_words = count_chars(content)
        if final_words > hard_max:
            self._log(
                f"  ⚠️ 本章实际 {final_words} 字，超出上限 {hard_max} 字"
                f"（目标约 {target_words} 字）"
            )
        return content

    def _word_bounds(self, suggested_words) -> tuple:
        """计算章节字数目标与硬上限。

        返回 (min_words, max_words, target_words, hard_max)。
        目标值限制在固定字数范围内，硬上限始终等于配置上限。
        """
        min_words = int(self.novel_config.get("min_words_per_chapter", 2000))
        max_words = int(self.novel_config.get("max_words_per_chapter", 3000))
        target_words = max(min_words, min(int(suggested_words or 2500), max_words))
        hard_max = max_words
        return min_words, max_words, target_words, hard_max

    def _continue_chapter(self, chapter_info: dict, content: str) -> str:
        """章节被截断时，携带结尾片段继续生成，直到完整或达到上限。"""
        chapter_num = chapter_info.get("chapter_num", 0)
        for _ in range(self.MAX_CONTINUATIONS):
            tail = content[-self.CONTINUATION_TAIL:]
            result = self.ai.generate(
                f"你正在续写小说《{self.title}》第{chapter_num}章的后续内容。"
                f"要求：只输出新增正文，不要重复或改写已有内容，从上一段结尾自然衔接，"
                f"保持文风与人物一致性，并逐步推进情节直至本章收尾。",
                f"【上一段结尾】\n{tail}\n\n请自然地继续写下去：",
            )
            self._track(result)
            content += result.text
            if not result.truncated:
                break
        return content

    def _expand_chapter(self, chapter_info: dict, content: str, min_words: int) -> str:
        """字数不足时，在结尾段之前插入补充段落（避免破坏故事收尾）。"""
        current = count_chars(content)
        if current >= min_words:
            return content

        self._log(f"  ⚠️ 本章仅 {current} 字，不足 {min_words} 字，正在补充细节...")
        tail = content[-self.CONTINUATION_TAIL:]
        result = self.ai.generate(
            f"你正在扩充小说《{self.title}》第{chapter_info.get('chapter_num', '')}章。"
            f"要求：只输出你新增的段落，用于补充场景描写、人物心理、对话细节，让章节更丰满；"
            f"不要改动章节现有的开头和结尾，不要重复已有内容。",
            f"【当前章节结尾】\n{tail}\n\n当前章节约 {current} 字，目标不少于 {min_words} 字。"
            f"请输出需要插入到正文中段的补充段落（不要结束故事，也不要改写现有内容）：",
        )
        self._track(result)
        insertion = result.text.strip()
        return self._insert_before_last_paragraph(content, insertion)

    @staticmethod
    def _insert_before_last_paragraph(content: str, insertion: str) -> str:
        """把插入文本放到正文最后一段之前。"""
        stripped = content.rstrip()
        if not insertion:
            return stripped
        lines = stripped.splitlines()
        i = len(lines) - 1
        while i >= 0 and lines[i].strip():
            i -= 1
        last_para = "\n".join(lines[i + 1 :])
        body = "\n".join(lines[: i + 1])
        if not last_para:
            return stripped + "\n\n" + insertion
        return body.rstrip() + "\n\n" + insertion + "\n\n" + last_para

    # =========================================
    # 4. 单章生成（带前文上下文，保存位置与批量一致）
    # =========================================
    def _load_prev_summary(self, chapter_num: int) -> str:
        """读取截至 chapter_num-1 章的最新概述文件内容。"""
        if not self.title:
            return ""
        scan_dir = self._runtime_dir()
        for n in range(chapter_num - 1, 0, -1):
            path = os.path.join(scan_dir, f"概述1-{n}.txt")
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                lines = content.splitlines()
                if lines and lines[0].startswith("《"):
                    content = "\n".join(lines[1:]).strip()
                return content
        return ""

    def _load_prev_chapter(self, chapter_num: int) -> str:
        """读取上一章章节文件的完整原文，用于单章生成时的衔接参考。"""
        if not self.title:
            return ""
        scan_dir = self._chapters_dir()
        prefix = f"第{chapter_num - 1}章_"
        for f in os.listdir(scan_dir):
            if f.startswith(prefix) and f.endswith(".txt"):
                with open(os.path.join(scan_dir, f), "r", encoding="utf-8") as fh:
                    content = fh.read().strip()
                lines = content.splitlines()
                if lines and lines[0].startswith("第"):
                    content = "\n".join(lines[1:]).strip()
                return content
        return ""

    def generate_single_chapter(
        self, chapter_info: dict, update_summary: bool = True, stop_check=None
    ) -> str:
        """生成单章：自动加载前文概述/上一章原文，保存到小说目录，并同步概述。"""
        chapter_num = chapter_info.get("chapter_num", 0)
        chapter_title = chapter_info.get("title", f"第{chapter_num}章")
        self._reset_stats()

        novel_dir = self._ensure_novel_dir()
        chapters_dir = self._chapters_dir()
        runtime_dir = self._runtime_dir()

        prev_summary = self._load_prev_summary(chapter_num)
        if prev_summary:
            self._log(f"  📎 已加载前文概述（第1-{chapter_num - 1}章）作为上下文")
        prev_chapter = self._load_prev_chapter(chapter_num)
        if prev_chapter:
            self._log(f"  📎 已加载第{chapter_num - 1}章原文作为衔接参考")

        content = self.generate_chapter(
            chapter_info, prev_summary, prev_chapter, stop_check=stop_check
        )

        chapter_path = os.path.join(chapters_dir, self._chapter_filename(chapter_num, chapter_title))
        with open(chapter_path, "w", encoding="utf-8") as f:
            f.write(f"第{chapter_num}章  {chapter_title}\n\n")
            f.write(content)

        self._log(f"\n✅ 第{chapter_num}章已保存到：{chapter_path}")
        self._log(f"📊 字数：{count_chars(content)} 字")

        if update_summary:
            summary = self.generate_summary(chapter_num, content)
            summary_path = os.path.join(runtime_dir, f"概述1-{chapter_num}.txt")
            with open(summary_path, "w", encoding="utf-8") as f:
                f.write(f"《{self.title}》第1-{chapter_num}章 概述\n\n")
                f.write(summary)
            self.cumulative_summary = summary
            self._log(f"  📝 概述1-{chapter_num} 已保存 → {summary_path}")

        self._print_stats("单章生成")
        return chapter_path

    # =========================================
    # 5. 批量生成全书章节（逐章保存 + 递增概述 + 断点续跑）
    # =========================================
    def _last_content(self) -> str:
        if self.chapters:
            return self.chapters[-1]["content"]
        return ""

    def _save_progress(self, path: str, chapter_num: int, summary: str, completed: bool = False):
        data = {
            "outline_signature": self._outline_signature(),
            "last_completed": chapter_num,
            "cumulative_summary": summary,
            "completed": completed,
            "updated_at": now_str(),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _load_progress(self, path: str) -> dict:
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def _detect_existing_progress(self) -> dict:
        """没有进度文件时，从已有概述文件推断进度（兼容老版本项目）。"""
        latest = 0
        summary_text = ""
        scan_dirs = [self._runtime_dir()]
        if self.novel_dir and os.path.isdir(self.novel_dir):
            scan_dirs.append(self.novel_dir)  # 兼容旧结构：概述直接放在小说根目录
        for scan_dir in scan_dirs:
            for f in os.listdir(scan_dir):
                m = re.match(r"概述1-(\d+)\.txt$", f)
                if m:
                    n = int(m.group(1))
                    if n > latest:
                        latest = n
                        with open(os.path.join(scan_dir, f), "r", encoding="utf-8") as fh:
                            content = fh.read().strip()
                        lines = content.splitlines()
                        if lines and lines[0].startswith("《"):
                            content = "\n".join(lines[1:]).strip()
                        summary_text = content
        if latest:
            self._log(f"  ♻️ 检测到已有概述文件，进度推断为第 {latest} 章")
            return {
                "last_completed": latest,
                "cumulative_summary": summary_text,
                "outline_signature": self._outline_signature(),
            }
        return None

    def _load_all_chapters(self) -> list:
        """从分章目录（兼容旧结构则扫描小说根目录）读取全部已生成章节。"""
        chapters = []
        scan_dirs = [self._chapters_dir()]
        if self.novel_dir and os.path.realpath(self.novel_dir) != os.path.realpath(scan_dirs[0]):
            scan_dirs.append(self.novel_dir)  # 兼容旧结构：章节直接在小说根目录
        seen = set()
        for scan_dir in scan_dirs:
            for f in os.listdir(scan_dir):
                m = re.match(r"第(\d+)章_(.+)\.txt$", f)
                if not m:
                    continue
                num = int(m.group(1))
                if num in seen:
                    continue
                seen.add(num)
                title = m.group(2)
                with open(os.path.join(scan_dir, f), "r", encoding="utf-8") as fh:
                    content = fh.read().strip()
                lines = content.splitlines()
                if lines and lines[0].startswith("第"):
                    content = "\n".join(lines[1:]).strip()
                chapters.append(
                    {
                        "chapter_num": num,
                        "title": title,
                        "content": content,
                        "word_count": count_chars(content),
                    }
                )
        chapters.sort(key=lambda c: c["chapter_num"])
        return chapters

    def generate_full_novel(self, resume: bool = True, stop_check=None) -> str:
        """根据大纲批量生成所有章节，支持断点续跑。"""
        if not self.outline:
            raise ValueError("请先调用 generate_outline() 生成大纲")
        self._check_stopped(stop_check)

        self._reset_stats()
        novel_dir = self._ensure_novel_dir()
        chapters_dir = self._chapters_dir()
        runtime_dir = self._runtime_dir()
        progress_path = self.progress_path

        self._log(f"\n🚀 开始生成《{self.title}》全部 {len(self.outline)} 章内容...\n")
        self.chapters = []
        self.cumulative_summary = ""

        resume_from = 0
        if resume:
            progress = self._load_progress(progress_path)
            if progress is None:
                progress = self._detect_existing_progress()
            if progress:
                if progress.get("outline_signature") == self._outline_signature():
                    resume_from = int(progress.get("last_completed", 0) or 0)
                    self.cumulative_summary = progress.get("cumulative_summary", "") or ""
                    if resume_from > 0:
                        self._log(f"  ♻️ 检测到上次进度：已生成到第 {resume_from} 章，将从第 {resume_from + 1} 章继续")
                else:
                    self._log("  ⚠️ 大纲内容已变化，忽略上次进度，从头生成")

        if resume_from > 0:
            # 断点续跑时把已生成的章节读回内存，保证「上一章原文」衔接上下文不丢
            existing = self._load_all_chapters()
            if existing:
                self.chapters = existing

        for i, chapter_info in enumerate(self.outline):
            self._check_stopped(stop_check)
            chapter_num = chapter_info.get("chapter_num", i + 1)
            chapter_title = chapter_info.get("title", f"第{chapter_num}章")

            if resume_from > 0 and chapter_num <= resume_from:
                self._log(f"  ⏭️ 跳过已完成的第{chapter_num}章")
                continue

            content = self.generate_chapter(chapter_info, self.cumulative_summary, self._last_content())
            self.chapters.append(
                {
                    "chapter_num": chapter_num,
                    "title": chapter_title,
                    "content": content,
                    "word_count": count_chars(content),
                }
            )

            # 单独保存本章
            chapter_path = os.path.join(chapters_dir, self._chapter_filename(chapter_num, chapter_title))
            with open(chapter_path, "w", encoding="utf-8") as f:
                f.write(f"第{chapter_num}章  {chapter_title}\n\n")
                f.write(content)
            self._log(f"  ✅ 第{chapter_num}章完成 ({count_chars(content)} 字) → {chapter_path}")

            # 生成递增概述并保存
            summary = self.generate_summary(chapter_num, content)
            self.cumulative_summary = summary
            summary_path = os.path.join(runtime_dir, f"概述1-{chapter_num}.txt")
            with open(summary_path, "w", encoding="utf-8") as f:
                f.write(f"《{self.title}》第1-{chapter_num}章 概述\n\n")
                f.write(summary)
            self._log(f"  📝 概述1-{chapter_num} 已保存 → {summary_path}")

            # 保存进度，中断后可续跑
            self._save_progress(progress_path, chapter_num, summary)

        # 汇总全部章节（含跳过的），导出完整合集
        self.chapters = self._load_all_chapters()
        if not self.chapters:
            raise ValueError("未能找到任何章节文件，请检查大纲")
        output_path = self.save_novel(novel_dir)

        self._save_progress(progress_path, len(self.outline), self.cumulative_summary, completed=True)
        self._log(f"\n🎉 小说《{self.title}》生成完成！共 {len(self.chapters)} 章")
        total_words = sum(ch["word_count"] for ch in self.chapters)
        self._log(f"📝 总字数：约 {total_words} 字")
        self._log(f"📁 保存位置：{novel_dir}")
        self._print_stats("全书生成")
        return output_path

    # =========================================
    # 6. 保存完整小说到文件
    # =========================================
    def save_novel(self, novel_dir: str) -> str:
        """按配置的格式（txt / md / docx）导出完整小说。"""
        fmt = self.output_config.get("format", "txt")
        separator = self.output_config.get("separator", True)
        final_dir = os.path.join(novel_dir, self.FINAL_DIR)
        os.makedirs(final_dir, exist_ok=True)
        filename = f"{self.title}_完整版.{fmt}"
        filepath = os.path.join(final_dir, filename)

        if fmt == "md":
            self._save_novel_md(filepath, separator)
        elif fmt == "docx":
            self._save_novel_docx(filepath)
        else:
            self._save_novel_txt(filepath, separator)

        # 作品设定文档：简介、类型、人物介绍、章节大纲（目录 + 各章设定）
        settings_path = os.path.join(final_dir, f"{self.title}_作品设定.txt")
        self._save_settings_doc(settings_path)
        return filepath

    def _save_settings_doc(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"《{self.title}》作品设定\n")
            f.write(f"{'=' * 50}\n\n")
            f.write(f"【类型】{self.genre}\n")
            f.write(f"【简介】{self.synopsis}\n\n")

            if self.characters:
                f.write("【主要人物】\n")
                for c in self.characters:
                    f.write(f"  {c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}\n")
                f.write("\n")

            f.write("【章节大纲】\n")
            chapter_meta = self.outline if self.outline else self.chapters
            for ch in chapter_meta:
                num = ch.get("chapter_num", "?")
                title = ch.get("title", "未命名")
                summary = ch.get("summary", "")
                emotion = ch.get("emotion", "")
                key_events = ch.get("key_events", []) or []
                f.write(f"\n第{num}章  {title}\n")
                if emotion:
                    f.write(f"  情感基调：{emotion}\n")
                if summary:
                    f.write(f"  {summary}\n")
                if key_events:
                    f.write("  关键事件：\n")
                    for e in key_events:
                        f.write(f"    - {e}\n")

    def _novel_meta_sections(self) -> str:
        parts = [f"【简介】\n{self.synopsis}\n"]
        if self.characters:
            parts.append("【主要人物】\n")
            parts.extend(
                f"  {c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}"
                for c in self.characters
            )
            parts.append("")
        return "\n".join(parts)

    def _save_novel_txt(self, filepath: str, separator: bool):
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"{'=' * 50}\n")
            f.write(f"  {self.title}\n")
            f.write(f"  类型：{self.genre}\n")
            f.write(f"{'=' * 50}\n\n")
            f.write(self._novel_meta_sections())

            f.write(f"{'=' * 50}\n")
            f.write("  目  录\n")
            f.write(f"{'=' * 50}\n")
            for ch in self.chapters:
                f.write(f"  第{ch['chapter_num']}章  {ch['title']}\n")
            f.write("\n\n")

            for ch in self.chapters:
                if separator:
                    f.write(f"\n{'─' * 50}\n\n")
                f.write(f"第{ch['chapter_num']}章  {ch['title']}\n\n")
                f.write(ch["content"])
                f.write("\n\n")

    def _save_novel_md(self, filepath: str, separator: bool):
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(f"# 《{self.title}》\n\n")
            f.write(f"- 类型：{self.genre}\n")
            f.write(f"- 简介：{self.synopsis}\n\n")
            if self.characters:
                f.write("## 主要人物\n\n")
                for c in self.characters:
                    f.write(f"- **{c.get('name', '')}**（{c.get('role', '')}）：{c.get('description', '')}\n")
                f.write("\n")
            f.write("## 目录\n\n")
            for ch in self.chapters:
                f.write(f"- 第{ch['chapter_num']}章  {ch['title']}\n")
            f.write("\n---\n\n")
            for ch in self.chapters:
                f.write(f"## 第{ch['chapter_num']}章  {ch['title']}\n\n")
                f.write(ch["content"])
                f.write("\n\n---\n\n")

    def _save_novel_docx(self, filepath: str):
        try:
            from docx import Document
        except ImportError as e:
            raise RuntimeError("导出 docx 需要安装 python-docx：pip install python-docx") from e

        doc = Document()
        doc.add_heading(f"《{self.title}》", level=0)
        doc.add_paragraph(f"类型：{self.genre}")
        doc.add_paragraph(f"【简介】{self.synopsis}")
        if self.characters:
            doc.add_heading("主要人物", level=1)
            for c in self.characters:
                doc.add_paragraph(f"{c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}")
        doc.add_heading("目录", level=1)
        for ch in self.chapters:
            doc.add_paragraph(f"第{ch['chapter_num']}章  {ch['title']}")
        doc.add_heading("正文", level=1)
        for ch in self.chapters:
            doc.add_heading(f"第{ch['chapter_num']}章  {ch['title']}", level=2)
            for para in ch["content"].splitlines():
                if para.strip():
                    doc.add_paragraph(para)
        doc.save(filepath)

    # =========================================
    # 7. 加载已有大纲
    # =========================================
    def load_outline(self, outline_path: str) -> dict:
        """从 JSON 文件加载已有大纲。"""
        with open(outline_path, "r", encoding="utf-8") as f:
            outline = json.load(f)

        self.title = outline.get("title", "未命名")
        self.genre = outline.get("genre", "")
        self.synopsis = outline.get("synopsis", "")
        self.outline = outline.get("chapters", [])
        self.characters = outline.get("characters", []) or []
        self.outline_style = str(outline.get("style", "")).strip()
        self.outline_audience = str(outline.get("audience", "")).strip()
        self.outline_path = outline_path
        self.novel_dir = os.path.join(self.output_dir, sanitize_filename(self.title))

        if not self.outline:
            self._log("  ⚠️ 该大纲文件中没有章节数据")
        else:
            self._log(f"📂 已加载大纲：《{self.title}》({len(self.outline)} 章)")
        return outline

    def pick_outline(self, title: str = "", outline_path: str = "") -> str:
        """按标题或路径选择大纲文件，未指定时选最近修改的。"""
        return pick_outline(self.output_dir, title=title, outline_path=outline_path)
