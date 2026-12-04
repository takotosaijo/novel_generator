"""通用工具函数：JSON 提取、文件名清洗、字数统计、大纲查找"""

import json
import os
import re
from datetime import datetime


def find_json_object(text: str):
    """从所有可解析的 JSON 对象中挑出最外层（跨度最大）的一个，返回 (obj, start, end)。

    只取“最右”会误伤嵌套 JSON（比如只拿到最后一章，而不是整个 chapters 对象）；
    只取“最左”又会被正文里的花括号干扰。取跨度最大的候选，
    可以同时避开这两个问题。找不到可解析的对象时返回 (None, None, None)。
    """
    text = text or ""
    best = None  # (end, start, obj)，end 越大表示越外层
    for m in re.finditer(r"\{", text):
        start = m.start()
        try:
            obj, raw_len = json.JSONDecoder().raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        end = start + raw_len
        if best is None or end > best[0]:
            best = (end, start, obj)
    if best is None:
        return None, None, None
    end, start, obj = best
    return obj, start, end


def extract_json(text: str) -> dict:
    """从 AI 输出中提取 JSON 对象。

    容忍代码块围栏（```json ... ```）以及前后附加的说明文字。

    Raises:
        ValueError: 输出为空或其中找不到合法的 JSON 对象。
    """
    if not text or not text.strip():
        raise ValueError("AI 输出为空，无法解析 JSON")

    cleaned = text.strip()
    # 去掉开头的 ``` 或 ```json 围栏
    cleaned = re.sub(r"^```(?:json|JSON)?\s*", "", cleaned)
    # 去掉结尾的 ``` 围栏
    cleaned = re.sub(r"\s*```$", "", cleaned)

    obj, start, end = find_json_object(cleaned)
    if obj is not None:
        return obj

    # 兜底：老逻辑，便于给出具体解析错误
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("输出中未找到 JSON 对象")
    candidate = cleaned[start : end + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON 解析失败: {e}") from e


def sanitize_filename(name: str, max_len: int = 60) -> str:
    """把标题清洗成可安全用作文件名/目录名的字符串。"""
    name = (name or "").strip()
    # 去掉书名号
    name = name.strip("《》")
    # 替换各平台非法字符（/ \ : * ? " < > | 以及换行等）
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    # 去掉控制字符、首尾空白和点
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip(" .")
    if not name:
        name = "未命名"
    return name[:max_len]


def count_chars(text: str) -> int:
    """统计正文字数：忽略所有空白字符（空格、换行、制表符）。"""
    return len(re.sub(r"\s", "", text or ""))


def now_str() -> str:
    """当前时间字符串，用于进度/日志记录。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_outline_files(output_dir: str) -> list:
    """递归查找 output 目录下所有 *_outline.json 文件，按修改时间倒序。"""
    if not os.path.isdir(output_dir):
        return []
    files = []
    for root, _dirs, names in os.walk(output_dir):
        for name in names:
            if name.endswith("_outline.json"):
                files.append(os.path.join(root, name))
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files


def pick_outline(output_dir: str, title: str = "", outline_path: str = "") -> str:
    """根据标题或路径选择大纲文件。

    - outline_path 非空时直接校验并返回；
    - title 非空时返回第一个标题匹配（书名号不敏感）的大纲；
    - 都没有时返回最近修改的大纲。

    Raises:
        FileNotFoundError: 找不到匹配的大纲。
    """
    if outline_path:
        if not os.path.exists(outline_path):
            raise FileNotFoundError(f"大纲文件不存在: {outline_path}")
        return outline_path

    files = find_outline_files(output_dir)
    if not files:
        raise FileNotFoundError(f"在 {output_dir} 下没有找到任何 *_outline.json 大纲文件")

    if title:
        target = title.strip("《》")
        for path in files:
            if os.path.basename(path).replace("_outline.json", "").strip("《》") == target:
                return path
        raise FileNotFoundError(f"没有找到标题为《{title}》的大纲，可用: {[os.path.basename(p) for p in files]}")

    return files[0]
