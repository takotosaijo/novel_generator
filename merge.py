"""小说合并脚本 - 将指定小说目录下的所有章节合并为一个完整文件。

用法：python merge.py [小说目录路径]
"""

import argparse
import json
import os
import re

from utils import count_chars


def get_chapter_num(filename: str) -> int:
    """从 '第N章_标题.txt' 中提取章节号，解析失败返回一个很大的数（排最后）。"""
    m = re.match(r"第(\d+)章_", filename)
    if m:
        return int(m.group(1))
    return 10**9


def load_outline_meta(novel_dir: str) -> dict:
    """读取大纲 JSON（若有），用于输出简介和人物。

    新结构下大纲存放在 .runtime/<书名>/ 下，兼容旧结构的小说根目录。
    """
    search_dirs = [novel_dir]
    runtime = os.path.join(os.path.dirname(novel_dir), ".runtime", os.path.basename(novel_dir))
    if os.path.isdir(runtime):
        search_dirs.append(runtime)
    for d in search_dirs:
        for f in os.listdir(d):
            if f.endswith("_outline.json"):
                try:
                    with open(os.path.join(d, f), "r", encoding="utf-8") as fh:
                        return json.load(fh)
                except (OSError, json.JSONDecodeError):
                    return {}
    return {}


def merge_chapters(novel_dir: str, output_path: str = "") -> str:
    """合并指定目录下的所有章节文件。"""
    if not os.path.isdir(novel_dir):
        raise FileNotFoundError(f"目录不存在：{novel_dir}")

    # 新结构章节在 <novel_dir>/章节/ 下；兼容旧结构直接放根目录
    chapters_dir = os.path.join(novel_dir, "章节")
    scan_dirs = [chapters_dir] if os.path.isdir(chapters_dir) else []
    scan_dirs.append(novel_dir)

    chapter_files = []
    for d in scan_dirs:
        for f in sorted(os.listdir(d)):
            if f.startswith("第") and f.endswith(".txt") and "章_" in f:
                chapter_files.append(os.path.join(d, f))
        if chapter_files:
            break
    if not chapter_files:
        raise FileNotFoundError(f"目录下没有找到章节文件：{novel_dir}")

    chapter_files.sort(key=lambda p: get_chapter_num(os.path.basename(p)))
    novel_name = os.path.basename(novel_dir)
    if not output_path:
        final_dir = os.path.join(novel_dir, "成品")
        os.makedirs(final_dir, exist_ok=True)
        output_path = os.path.join(final_dir, f"{novel_name}_完整版.txt")

    meta = load_outline_meta(novel_dir)

    print(f"📖 合并小说：《{novel_name}》")
    print(f"  共 {len(chapter_files)} 章")

    with open(output_path, "w", encoding="utf-8") as out:
        out.write("=" * 50 + "\n")
        out.write(f"  {novel_name}\n")
        if meta.get("genre"):
            out.write(f"  类型：{meta.get('genre')}\n")
        out.write("=" * 50 + "\n\n")

        if meta.get("synopsis"):
            out.write(f"【简介】\n{meta.get('synopsis')}\n\n")

        if meta.get("characters"):
            out.write("【主要人物】\n")
            for c in meta["characters"]:
                out.write(f"  {c.get('name', '')}（{c.get('role', '')}）：{c.get('description', '')}\n")
            out.write("\n")

        out.write("目  录\n")
        out.write("-" * 50 + "\n")
        for path in chapter_files:
            title = os.path.basename(path).replace(".txt", "").replace("_", " ", 1)
            out.write(f"  {title}\n")
        out.write("\n" + "=" * 50 + "\n\n")

        total_words = 0
        for filepath in chapter_files:
            with open(filepath, "r", encoding="utf-8") as ch:
                content = ch.read().strip()
            total_words += count_chars(content)
            out.write(content)
            out.write("\n\n")
            out.write("-" * 50 + "\n\n")

    total_size = os.path.getsize(output_path)
    print(f"  ✅ 合并完成：{output_path}")
    print(f"  📄 文件大小：{total_size / 1024:.1f} KB，正文约 {total_words} 字")
    return output_path


def main():
    parser = argparse.ArgumentParser(description="📖 合并小说章节为完整版文件")
    parser.add_argument("novel_dir", nargs="?", help="小说目录路径（不填则交互选择）")
    parser.add_argument("--out", default="", help="输出文件路径（默认写到小说目录下）")
    args = parser.parse_args()

    if args.novel_dir:
        novel_dir = args.novel_dir
    else:
        output_dir = "output"
        if not os.path.isdir(output_dir):
            print("❌ 没有找到 output 目录")
            return

        novels = [
            d for d in os.listdir(output_dir)
            if os.path.isdir(os.path.join(output_dir, d))
        ]
        if not novels:
            print("❌ output 目录下没有小说")
            return

        print("\n📂 可用的小说：")
        for i, name in enumerate(novels, 1):
            print(f"  {i}. {name}")

        while True:
            try:
                choice = int(input("\n选择编号：").strip())
            except ValueError:
                print("  ⚠️ 请输入有效数字")
                continue
            if 1 <= choice <= len(novels):
                break
            print("  ⚠️ 无效选择")
        novel_dir = os.path.join(output_dir, novels[choice - 1])

    try:
        merge_chapters(novel_dir, args.out)
    except (FileNotFoundError, ValueError) as e:
        print(f"❌ {e}")


if __name__ == "__main__":
    main()
