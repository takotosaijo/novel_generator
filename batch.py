"""小说自动生成器 - 命令行批量脚本。

用法：
  python batch.py outline --title "星辰大海" --genre "科幻" --synopsis "人类走向星际..." --chapters 15
  python batch.py generate                      # 从大纲生成全部章节（默认断点续跑）
  python batch.py generate --restart            # 忽略进度，从头重新生成
  python batch.py generate --title "拾页"       # 指定小说
  python batch.py chapter --num 3 --title "拾页"
  python batch.py config                        # 查看当前配置
"""

import argparse
import os
import sys

import yaml

from ai_client import AIClientError
from config_manager import load_config
from generator import NovelGenerator


def build_parser():
    parser = argparse.ArgumentParser(description="🖊️ 小说自动生成器 - 命令行模式")
    subparsers = parser.add_subparsers(dest="command", help="可用命令")

    # outline 命令
    outline_parser = subparsers.add_parser("outline", help="生成小说大纲")
    outline_parser.add_argument("--title", required=True, help="小说标题")
    outline_parser.add_argument("--genre", default="玄幻", help="小说类型")
    outline_parser.add_argument("--synopsis", required=True, help="故事梗概")
    outline_parser.add_argument("--chapters", type=int, default=10, help="章节数量")
    outline_parser.add_argument(
        "--characters", nargs="*", default=[], help="人物列表 (格式: 名字|定位|简介)"
    )

    # generate 命令
    gen_parser = subparsers.add_parser("generate", help="从大纲生成全部章节（含递增概述）")
    gen_parser.add_argument("--title", default="", help="小说标题（不填则用最近修改的大纲）")
    gen_parser.add_argument("--outline", default="", help="指定大纲 JSON 文件路径")
    mode = gen_parser.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true", help="续跑上次进度（默认）")
    mode.add_argument("--restart", action="store_true", help="忽略进度，从头重新生成")

    # chapter 命令
    chapter_parser = subparsers.add_parser("chapter", help="生成指定章节")
    chapter_parser.add_argument("--num", type=int, required=True, help="章节编号")
    chapter_parser.add_argument("--title", default="", help="小说标题（不填则用最近修改的大纲）")
    chapter_parser.add_argument("--outline", default="", help="指定大纲 JSON 文件路径")
    chapter_parser.add_argument(
        "--no-summary", action="store_true", help="生成章节后不同步递增概述"
    )

    # config 命令
    subparsers.add_parser("config", help="显示当前配置")

    return parser.parse_args()


def make_generator() -> NovelGenerator:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(script_dir, "config.yaml")
    config = load_config(config_path)
    return NovelGenerator(config)


def load_outline_for(gen: NovelGenerator, title: str, outline_path: str):
    path = gen.pick_outline(title=title, outline_path=outline_path)
    gen.load_outline(path)
    return path


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return

    try:
        gen = make_generator()

        if args.command == "config":
            print(yaml.dump(gen.config, allow_unicode=True, default_flow_style=False))

        elif args.command == "outline":
            gen.generate_outline(
                title=args.title,
                genre=args.genre,
                synopsis=args.synopsis,
                num_chapters=args.chapters,
                characters=args.characters or None,
            )

        elif args.command == "generate":
            load_outline_for(gen, args.title, args.outline)
            gen.generate_full_novel(resume=not args.restart)

        elif args.command == "chapter":
            load_outline_for(gen, args.title, args.outline)
            chapter_info = next(
                (ch for ch in gen.outline if ch.get("chapter_num") == args.num), None
            )
            if not chapter_info:
                print(f"❌ 未找到第{args.num}章")
                sys.exit(1)
            gen.generate_single_chapter(chapter_info, update_summary=not args.no_summary)

    except (AIClientError, FileNotFoundError, ValueError) as e:
        print(f"❌ {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n⏹️  已取消")
        sys.exit(130)


if __name__ == "__main__":
    main()
