"""把旧 output/<书名> 数据复制到新项目目录。

用法：
  python migrate_projects.py --dry-run
  python migrate_projects.py
"""

import argparse
import json
import os

from config_manager import load_config
from project_store import ProjectStore


def main():
    parser = argparse.ArgumentParser(
        description="将旧 output 小说整理到新项目目录（保留旧目录）"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只检查将复制和冲突的文件，不写入",
    )
    args = parser.parse_args()

    base_dir = os.path.dirname(os.path.abspath(__file__))
    config = load_config(os.path.join(base_dir, "config.yaml"))
    store = ProjectStore(config)
    results = store.migrate_legacy_storage(dry_run=args.dry_run)

    if not results:
        print("所有历史项目已经位于新格式目录中。")
        return 0

    for result in results:
        print(
            f"[{result['status']}] {result['title']} "
            f"({result['project_id']}) "
            f"复制 {result['files_copied']} 个，"
            f"相同 {result['files_identical']} 个"
        )
        if result["source_workspace"]:
            print(f"  旧作品：{result['source_workspace']}")
        if result["source_runtime"]:
            print(f"  旧运行数据：{result['source_runtime']}")
        for conflict in result.get("conflicts", []):
            print(f"  冲突：{conflict}")

    conflicts = [result for result in results if result["status"] == "conflict"]
    if conflicts:
        print("\n存在内容冲突，冲突项目没有切换目录，也没有覆盖任何文件。")
        return 1
    if args.dry_run:
        print("\n以上为预检结果，未写入任何文件。")
    else:
        print("\n迁移完成。旧目录已保留，可核对后再决定是否清理。")
    print(json.dumps({"projects": len(results)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
