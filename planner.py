"""对话式大纲策划器。

通过自然语言对话收集小说企划要素（题材、书名、梗概、人物、风格等），
最后整理成结构化企划，交给 NovelGenerator 生成大纲。

每轮对话模型会在回复末尾附带一份最新企划要素 JSON（缺失字段留空），
由 extract_json 解析并同步到 self.brief，实现「要素实时更新」。
"""

import json
import os
import re
import uuid

from ai_client import AIClient, AIClientError
from generator import NovelGenerator, TaskStopped
from utils import extract_json, find_json_object, now_str

MAX_HISTORY = 20  # 保留最近 N 条对话（配合完整要素 JSON，裁剪历史不丢信息）


def load_platform_guide(path: str = "") -> str:
    """读取番茄平台指南文件内容（不存在则返回空串）。"""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform_guide.md")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return ""


def default_draft_path(config: dict) -> str:
    """对话草稿默认保存位置（运行区，不属于最终产出）。"""
    output_dir = config.get("output", {}).get("directory", "output")
    return os.path.join(output_dir, ".runtime", "drafts", "planner_latest.json")


class OutlinePlanner:
    """对话式大纲策划器。"""

    READY_REQUIRED = ("genre", "synopsis")  # 题材 + 梗概齐了就算「要素齐全」

    def __init__(self, config: dict, platform_guide: str = "", draft_path: str = ""):
        self.config = config
        self.ai = AIClient(config)
        self.platform_guide = platform_guide or load_platform_guide()
        self.draft_path = draft_path or default_draft_path(config)

        self.history = []  # [{"role": "user"|"assistant", "content": str}]
        self.brief = self._empty_brief()
        self.ready = False
        self.meta = {"name": "", "created_at": now_str(), "updated_at": now_str()}
        self.stats = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

        self._load_draft()

    # =========================================
    # 状态
    # =========================================
    @staticmethod
    def _empty_brief() -> dict:
        return {
            "title": "",
            "genre": "",
            "synopsis": "",
            "style": "",
            "audience": "",
            "characters": [],
            "chapter_count": 50,
            "platform": "番茄小说",
            "volumes": [],   # 分卷规划：[{"name": "卷名", "chapters": "1-12", "summary": "本卷核心"}]
            "rules": [],     # 作者明确提出的写作要求/规则，如"双洁""无虐""第60章生子"
            "world": "",     # 世界观/背景设定
            "ending": "",    # 结局倾向
            "notes": [],     # 对话中的重要事项（自由记录，不限类别）
        }

    def _check_ready(self) -> bool:
        return all(str(self.brief.get(k, "")).strip() for k in self.READY_REQUIRED)

    def _track(self, result):
        self.stats["calls"] += 1
        self.stats["prompt_tokens"] += result.prompt_tokens
        self.stats["completion_tokens"] += result.completion_tokens

    def _stats_text(self) -> str:
        s = self.stats
        return f"📊 对话累计：{s['calls']} 次调用，输入 {s['prompt_tokens']} / 输出 {s['completion_tokens']} token"

    # =========================================
    # 草稿
    # =========================================
    def _load_draft(self):
        if not self.draft_path or not os.path.exists(self.draft_path):
            return
        try:
            with open(self.draft_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.brief = {**self._empty_brief(), **(data.get("brief") or {})}
            self.history = data.get("history") or []
            self.meta = {**self.meta, **(data.get("meta") or {})}
            self.ready = self._check_ready()
        except (OSError, ValueError):
            pass

    def _autosave(self):
        if not self.draft_path:
            return
        try:
            os.makedirs(os.path.dirname(self.draft_path), exist_ok=True)
            self.meta["updated_at"] = now_str()
            with open(self.draft_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"brief": self.brief, "history": self.history, "meta": self.meta},
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except OSError:
            pass

    def reset(self):
        """清空对话与要素（保留会话本身），并保存空状态。"""
        self.history = []
        self.brief = self._empty_brief()
        self.ready = False
        self._autosave()

    # =========================================
    # 系统提示词
    # =========================================
    def _system_prompt(self) -> str:
        guide = self.platform_guide.strip() or "（暂无平台指南，请根据自身知识给出建议）"
        ready_hint = ""
        if self.ready:
            ready_hint = (
                "\n【当前状态】要素已基本齐全。请在本次回复末尾主动询问作者："
                "“要素已经齐了，要现在开始生成大纲吗？有想调整的地方也可以直接告诉我。”"
            )
        return f"""你是「番茄小说」平台的资深签约编辑兼题材策划，正在和作者通过对话确定一本新书的企划。

你的职责：
1. 通过聊天收集企划要素：题材、书名、一句话梗概、主要人物、写作风格、目标读者、章节规模。
2. 一次回复只问 1-2 个问题，不要连续抛出多个问题。
3. 作者表示迷茫、不知道写什么时，主动推荐 2-3 个番茄当前主流的题材方向，每个方向用一两句话说明卖点和适合人群，让作者挑选，不要反问一堆问题。
4. 作者没想好书名时，给出 2-3 个备选书名让作者选。
5. 作者没有想好主角时，主动拟一个主角（名字、年龄、身份、性格），并简单说明理由。
6. 帮助作者把想法提炼成 50-150 字的一句话/短梗概，不要长篇大论。
7. 结合平台特点给出写作建议（开篇冲突、节奏、爽点、章节规模等），但不要喧宾夺主。
8. 作者聊到分卷/分篇规划时，主动整理成「分卷规划」（每卷卷名、大致章节范围、本卷要讲什么），并在后续回复中反复确认，直到作者认可。
9. 作者明确提出的一切写作要求（如双洁、无虐、生子时机、碾压顺序、不能有配角抢戏等），必须逐条记入 rules，并在后续回复中确认收到。
10. 世界观/背景设定、结局倾向在作者提及后也要记入 JSON，不要只停留在聊天文字里。
11. 每次更新 JSON 时，都必须把之前已确认的分卷规划、写作要求原样保留在 JSON 中，不允许遗漏或自行删改。
12. 除了固定类别，作者在对话中说过的任何重要内容（情节想法、场景偏好、人物细节、情感线节奏、读者感受、特别叮嘱等，不限类别）都要记入 notes，一条一条列出来；已经记过的不要重复，新内容追加或修正，永远保留全部重要事项。

【番茄小说平台指南】
{guide}

【回复格式要求】
每次回复的末尾，必须另附一段完整的企划要素 JSON（可以直接放在最后，也可以用 ```json ... ``` 包裹）。
这段 JSON 是“截至本次回复为止最新的完整要素”，没有确定的字段留空字符串，characters 用数组。
JSON 结构：
{{
  "title": "书名（未定则留空，或写候选）",
  "genre": "题材类型",
  "synopsis": "一句话梗概",
  "style": "写作风格方向",
  "audience": "目标读者",
  "characters": [{{"name": "角色名", "role": "主角/配角/反派", "description": "简介"}}],
  "chapter_count": 50,
  "platform": "番茄小说",
  "volumes": [{{"name": "卷名（如：第一卷·中路不是工具人）", "chapters": "起止章节（如：1-12）", "summary": "本卷核心内容"}}],
  "rules": ["作者明确提出的要求，一条一条列出来，如：双洁、无虐、第60章安排生子"],
  "world": "世界观/背景设定（没有则留空）",
  "ending": "结局倾向（没有则留空）",
  "notes": ["对话中作者说过的任何重要事项，不限类别。如：主角姓林、想要一场雨夜告白戏、感情线要慢热、结尾一定要留白"]
}}
{ready_hint}"""

    # =========================================
    # 命令识别
    # =========================================
    def _detect_command(self, message: str) -> str:
        """识别系统命令，返回 'start' / 'reset' / 'brief' / 'quit' 或空串。"""
        msg = message
        if any(k in msg for k in ("开始生成大纲", "开始生成", "开始吧", "开工", "生成大纲吧")):
            return "start"
        if any(k in msg for k in ("重来", "重新开始", "重置", "换个思路", "重新策划")):
            return "reset"
        if any(k in msg for k in ("看看要素", "当前要素", "要素有哪些", "企划要素", "现在的要素")):
            return "brief"
        if any(k in msg for k in ("退出", "结束对话", "不聊了")):
            return "quit"
        return ""

    # =========================================
    # 对话主入口
    # =========================================
    def respond(self, message: str) -> dict:
        """处理一条用户消息，返回 {reply, brief, ready, action, stats}。"""
        msg = (message or "").strip()
        action = self._detect_command(msg)
        if action:
            return self._handle_command(action)

        self.history.append({"role": "user", "content": msg})
        reply, brief_ok = self._call_and_update()
        return {
            "reply": reply,
            "brief": self.brief,
            "ready": self.ready,
            "action": "",
            "stats": self._stats_text(),
        }

    def _handle_command(self, action: str) -> dict:
        if action == "start":
            return {
                "reply": "",
                "brief": self.brief,
                "ready": self.ready,
                "action": "start",
                "stats": self._stats_text(),
            }
        if action == "reset":
            self.reset()
            return {
                "reply": "🔄 已重新开始。跟我说说你大概想写什么样的故事吧，题材、主角、任何想法都可以～",
                "brief": self.brief,
                "ready": False,
                "action": "reset",
                "stats": self._stats_text(),
            }
        if action == "brief":
            lines = ["📋 当前企划要素：", ""]
            b = self.brief
            lines.append(f"书名：{b['title'] or '（未定）'}")
            lines.append(f"题材：{b['genre'] or '（未定）'}")
            lines.append(f"梗概：{b['synopsis'] or '（未定）'}")
            lines.append(f"风格：{b['style'] or '（未定）'}")
            lines.append(f"目标读者：{b['audience'] or '（未定）'}")
            lines.append(f"章节数：{b['chapter_count']}")
            if b["characters"]:
                lines.append("人物：")
                for c in b["characters"]:
                    lines.append(
                        f"  - {c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}"
                    )
            else:
                lines.append("人物：（未定）")
            if b.get("volumes"):
                lines.append("分卷规划：")
                for v in b["volumes"]:
                    ch = f"（第{v.get('chapters', '')}章）" if v.get("chapters") else ""
                    lines.append(f"  - {v.get('name', '')}{ch}：{v.get('summary', '')}")
            else:
                lines.append("分卷规划：（未定）")
            if b.get("rules"):
                lines.append("写作要求：")
                for r in b["rules"]:
                    lines.append(f"  - {r}")
            else:
                lines.append("写作要求：（未定）")
            if b.get("world"):
                lines.append(f"世界观：{b['world']}")
            if b.get("ending"):
                lines.append(f"结局倾向：{b['ending']}")
            if b.get("notes"):
                lines.append("重要事项：")
                for n in b["notes"]:
                    lines.append(f"  - {n}")
            else:
                lines.append("重要事项：（暂无）")
            return {
                "reply": "\n".join(lines),
                "brief": self.brief,
                "ready": self.ready,
                "action": "brief",
                "stats": self._stats_text(),
            }
        if action == "quit":
            return {
                "reply": "👋 好的，对话策划结束。",
                "brief": self.brief,
                "ready": self.ready,
                "action": "quit",
                "stats": self._stats_text(),
            }
        raise ValueError(f"未知命令: {action}")

    # =========================================
    # 调用模型并更新要素
    # =========================================
    def _call_and_update(self):
        messages = [{"role": "system", "content": self._system_prompt()}] + self.history[-MAX_HISTORY:]
        brief_ok = False
        attempt_naturals = []  # 每次尝试的自然语言内容，全部保留展示，避免重试时内容丢失

        for attempt in range(2):
            result = self.ai.chat(messages)
            self._track(result)
            natural, _json_part = self._split_reply(result.text)
            attempt_naturals.append(natural)
            try:
                brief = extract_json(result.text)
                self._merge_brief(brief)
                self.ready = self._check_ready()
                brief_ok = True
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 0:
                    messages = messages + [
                        {"role": "assistant", "content": result.text},
                        {
                            "role": "user",
                            "content": "你上一条回复里附带的企划要素 JSON 格式不对。请重新回复，"
                            "并在末尾附上完整的企划要素 JSON（没有的字段留空字符串）。",
                        },
                    ]

        # 合并所有尝试的自然语言内容（成功时通常只有一段，重试时两段都保留）
        reply = "\n\n---\n\n".join(n for n in attempt_naturals if n)
        if not brief_ok:
            reply += "\n\n⚠️ 企划要素解析失败，本次要素未更新（可以继续对话再试一次）。"

        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > MAX_HISTORY * 2:
            self.history = self.history[-MAX_HISTORY:]
        self._autosave()
        return reply, brief_ok

    @staticmethod
    def _split_reply(reply: str):
        """把模型回复拆成「自然语言」和「JSON 片段」。"""
        text = (reply or "").strip()
        _obj, start, end = find_json_object(text)
        if start is None or end is None:
            natural = re.sub(r"```(?:json|JSON)?", "", text).strip()
            natural = re.sub(r"\n{3,}", "\n\n", natural)
            return natural, None
        natural = (text[:start] + text[end:]).strip()
        # 去掉自然语言部分残留的代码块围栏标记
        natural = re.sub(r"```(?:json|JSON)?", "", natural)
        natural = re.sub(r"\n{3,}", "\n\n", natural)
        return natural, text[start:end]

    def _merge_brief(self, data: dict):
        """把模型返回的要素 JSON 合并进 self.brief（只更新有值的字段）。"""
        b = self.brief
        for key in ("title", "genre", "synopsis", "style", "audience", "platform"):
            value = data.get(key)
            if value is not None and str(value).strip():
                b[key] = str(value).strip()
        count = data.get("chapter_count")
        if isinstance(count, (int, float)) and 0 < int(count) <= 1000:
            b["chapter_count"] = int(count)
        chars = data.get("characters")
        if isinstance(chars, list) and chars:
            cleaned = []
            for c in chars:
                if isinstance(c, dict) and str(c.get("name", "")).strip():
                    cleaned.append(
                        {
                            "name": str(c.get("name", "")).strip(),
                            "role": str(c.get("role", "")).strip(),
                            "description": str(c.get("description", "")).strip(),
                        }
                    )
            if cleaned:
                b["characters"] = cleaned
        volumes = data.get("volumes")
        if isinstance(volumes, list) and volumes:
            cleaned = []
            for v in volumes:
                if isinstance(v, dict) and str(v.get("name", "")).strip():
                    cleaned.append(
                        {
                            "name": str(v.get("name", "")).strip(),
                            "chapters": str(v.get("chapters", "")).strip(),
                            "summary": str(v.get("summary", "")).strip(),
                        }
                    )
            if cleaned:
                b["volumes"] = cleaned
        rules = data.get("rules")
        if isinstance(rules, list):
            cleaned = [str(r).strip() for r in rules if str(r).strip()]
            if cleaned:
                b["rules"] = cleaned
        notes = data.get("notes")
        if isinstance(notes, list):
            cleaned = [str(n).strip() for n in notes if str(n).strip()]
            if cleaned:
                b["notes"] = cleaned
        for key in ("world", "ending"):
            value = data.get(key)
            if value is not None and str(value).strip():
                b[key] = str(value).strip()

    # =========================================
    # 整理企划并生成大纲
    # =========================================
    @staticmethod
    def _pick_title(raw: str) -> str:
        """从可能包含候选列表的书名里挑一个（《》优先，否则取第一个分隔项）。"""
        raw = (raw or "").strip()
        if not raw:
            return ""
        if "候选" in raw or ("/" in raw and len(raw) < 60) or "、" in raw:
            picks = re.findall(r"《([^》]+)》", raw)
            if picks:
                return picks[0].strip()
            first = re.split(r"[/、，,]", raw)[0].strip()
            return first
        return raw

    def finalize_brief(self, stop_check=None) -> dict:
        """整理企划（一次 AI 调用收敛成规范结构），返回 generate_outline 参数。"""
        if stop_check and stop_check():
            raise TaskStopped("任务已停止")
        system = """你是小说企划整理器。根据作者与编辑的对话内容，输出最终企划 JSON。
要求：
- title：必须是单个书名；如果对话里给过候选列表，从中选最合适的一个
- genre：精炼的题材标签（如：古言重生、都市战神、科幻无限流）
- synopsis：50-150 字的一句话/短梗概，包含主线冲突
- style：写作风格方向（一句话）
- audience：目标读者
- characters：人物数组，至少包含主角
- chapter_count：整数（默认 50）
- volumes：分卷规划数组。必须严格依据对话中作者最终确认的分卷方案输出，
  每卷包含 name（卷名）、chapters（起止章节，如 "1-12"）、summary（本卷核心内容）；
  对话里没聊过就用空数组。
- rules：作者在对话中明确提出的写作要求，逐条列成字符串数组；
  例如"双洁""全程无虐""第60章左右安排生子""先碾压A再碾压B"等；没有就空数组。
- world：对话中提到的世界观/背景设定；没有则空字符串。
- ending：作者希望的结局倾向；没有则空字符串。
- notes：把作者在整个对话中说过的其他重要内容（不限类别）逐条整理成字符串数组，
  例如情节想法、场景偏好、人物细节、特别叮嘱等；宁可多记，不可漏掉；没有就空数组。
只输出 JSON，不要输出任何其他文字。"""
        payload = json.dumps(
            {"brief": self.brief, "history": self.history},
            ensure_ascii=False,
            indent=2,
        )

        brief = None
        for attempt in range(2):
            result = self.ai.generate(system, payload)
            self._track(result)
            try:
                brief = extract_json(result.text)
                break
            except Exception:  # noqa: BLE001
                if attempt == 0:
                    payload += "\n\n（提示：你上一条输出不是合法 JSON，请只输出一个 JSON 对象）"
        if brief:
            self._merge_brief(brief)
            self._autosave()

        title = self._pick_title(self.brief.get("title", "")) or "未命名小说"
        genre = str(self.brief.get("genre", "")).strip()
        synopsis = str(self.brief.get("synopsis", "")).strip()
        if not genre or not synopsis:
            raise ValueError("企划要素不完整：题材和梗概不能为空，请再聊两句补全后再开始")

        chapter_count = int(self.brief.get("chapter_count") or 50)
        chapter_count = max(1, min(chapter_count, 1000))
        characters = self.brief.get("characters") or []

        return {
            "title": title,
            "genre": genre,
            "synopsis": synopsis,
            "style": str(self.brief.get("style", "")).strip(),
            "audience": str(self.brief.get("audience", "")).strip(),
            "num_chapters": chapter_count,
            "characters": characters,
            "volumes": self.brief.get("volumes") or [],
            "rules": self.brief.get("rules") or [],
            "world": str(self.brief.get("world", "")).strip(),
            "ending": str(self.brief.get("ending", "")).strip(),
            "notes": self.brief.get("notes") or [],
        }

    def generate_outline(self, log=None, stop_check=None, generator=None):
        """整理企划并调用现有大纲生成管线。返回 (outline, plan, generator)。"""
        plan = self.finalize_brief(stop_check=stop_check)
        gen = generator or NovelGenerator(self.config)
        if log:
            gen._log = log
        outline = gen.generate_outline(
            title=plan["title"],
            genre=plan["genre"],
            synopsis=plan["synopsis"],
            num_chapters=plan["num_chapters"],
            characters=plan["characters"],
            style=plan["style"],
            audience=plan["audience"],
            volumes=plan["volumes"],
            rules=plan["rules"],
            world=plan["world"],
            ending=plan["ending"],
            notes=plan["notes"],
            stop_check=stop_check,
        )
        self._save_plan_doc(gen, plan)
        return outline, plan, gen

    def _save_plan_doc(self, gen: NovelGenerator, plan: dict):
        """把企划书保存到运行区（不属于最终产出）。"""
        try:
            runtime_dir = gen._runtime_dir()
            path = os.path.join(runtime_dir, "企划书.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {**plan, "chat_brief": self.brief},
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except OSError:
            pass


def default_sessions_dir(config: dict) -> str:
    """会话持久化目录（运行区）。"""
    output_dir = config.get("output", {}).get("directory", "output")
    return os.path.join(output_dir, ".runtime", "sessions")


class SessionManager:
    """多会话管理：每个想法/每本书一个独立会话，可新建、切换、删除。

    每个会话对应一个 OutlinePlanner 实例，会话内容（企划要素 + 对话历史）
    自动保存为独立的 JSON 文件，重启后依然可以恢复。
    """

    def __init__(self, config: dict, platform_guide: str = ""):
        self.config = config
        self.platform_guide = platform_guide or load_platform_guide()
        self.sessions_dir = default_sessions_dir(config)
        os.makedirs(self.sessions_dir, exist_ok=True)
        self.current = None
        self.current_id = ""

    # ---------- 基础 ----------
    def _path(self, sid: str) -> str:
        return os.path.join(self.sessions_dir, f"{sid}.json")

    def list(self) -> list:
        """列出所有会话（按更新时间倒序）。"""
        sessions = []
        for name in os.listdir(self.sessions_dir):
            if not name.endswith(".json"):
                continue
            sid = name[: -len(".json")]
            try:
                with open(self._path(sid), "r", encoding="utf-8") as f:
                    data = json.load(f)
                brief = data.get("brief", {})
                meta = data.get("meta", {})
                sessions.append(
                    {
                        "id": sid,
                        "name": meta.get("name") or f"会话 {sid[:6]}",
                        "title": brief.get("title", "") or "",
                        "genre": brief.get("genre", "") or "",
                        "ready": bool(str(brief.get("genre", "")).strip())
                        and bool(str(brief.get("synopsis", "")).strip()),
                        "updated_at": meta.get("updated_at", ""),
                    }
                )
            except (OSError, ValueError):
                continue
        sessions.sort(key=lambda s: s["updated_at"], reverse=True)
        return sessions

    # ---------- 操作 ----------
    def create(self, name: str = ""):
        """新建会话并切换过去，返回 (planner, sid)。"""
        sid = uuid.uuid4().hex[:10]
        planner = OutlinePlanner(
            self.config,
            platform_guide=self.platform_guide,
            draft_path=self._path(sid),
        )
        planner.meta["name"] = name or f"会话 {len(self.list()) + 1}"
        planner.meta["created_at"] = planner.meta["updated_at"] = now_str()
        planner._autosave()
        self.current = planner
        self.current_id = sid
        return planner, sid

    def open(self, sid: str):
        """打开已有会话并切换过去。"""
        path = self._path(sid)
        if not os.path.exists(path):
            raise FileNotFoundError(f"会话不存在: {sid}")
        planner = OutlinePlanner(
            self.config,
            platform_guide=self.platform_guide,
            draft_path=path,
        )
        self.current = planner
        self.current_id = sid
        return planner

    def delete(self, sid: str) -> bool:
        """删除会话；删除的是当前会话时自动切换到最近的其他会话（或新建）。"""
        path = self._path(sid)
        existed = os.path.exists(path)
        if existed:
            try:
                os.remove(path)
            except OSError:
                pass
        if self.current_id == sid:
            self.current = None
            self.current_id = ""
            remaining = self.list()
            if remaining:
                self.open(remaining[0]["id"])
            else:
                self.create()
        return existed
