"""小说项目管理、修改历史和作品导出。

新版本以项目作为小说创作的主实体。每个项目使用稳定 ID，构思、大纲、
章节、修改历史和导出文件都保存在项目自己的目录中，书名只用于展示和
文件命名，不再承担跨模块唯一标识的职责。
"""

import copy
import difflib
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid

from generator import NovelGenerator
from planner import OutlinePlanner, load_platform_guide
from utils import count_chars, now_str, sanitize_filename


PROJECTS_DIR = ".projects"
LEGACY_RUNTIME_DIR = ".runtime"
FINAL_DIR = "成品"
CHAPTERS_DIR = "章节"


class ProjectError(Exception):
    """可直接展示给用户的项目操作错误。"""


def _read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def _write_json(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.tmp-{uuid.uuid4().hex}"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def _write_text(path: str, content: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.tmp-{uuid.uuid4().hex}"
    with open(temp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(temp, path)


def _chapter_num(filename: str):
    match = re.match(r"^第(\d+)章_(.+)\.txt$", filename)
    return int(match.group(1)) if match else None


def _title_from_filename(filename: str, default: str = "") -> str:
    match = re.match(r"^第\d+章_(.+)\.txt$", filename)
    return match.group(1) if match else default


class ProjectStore:
    """项目仓库。"""

    def __init__(self, config: dict, platform_guide: str = ""):
        self.config = config
        self.output_dir = config.get("output", {}).get("directory", "output")
        self.projects_dir = os.path.join(self.output_dir, PROJECTS_DIR)
        self.platform_guide = platform_guide or load_platform_guide()
        self._lock = threading.RLock()
        self.current = None
        self.current_id = ""
        os.makedirs(self.projects_dir, exist_ok=True)
        self._migrate_legacy()
        self._ensure_project()

    # =========================================
    # 路径与基础数据
    # =========================================
    @staticmethod
    def _valid_id(project_id: str) -> bool:
        return bool(re.match(r"^[A-Za-z0-9_-]{1,80}$", project_id or ""))

    def project_dir(self, project_id: str) -> str:
        if not self._valid_id(project_id):
            raise ProjectError("项目 ID 非法")
        return os.path.join(self.projects_dir, project_id)

    def _meta_path(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "project.json")

    def conversation_path(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "conversation.json")

    def outline_path(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "outline.json")

    def outline_history_path(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "history", "outline.json")

    def chapter_history_path(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "history", "chapters.json")

    def exports_dir(self, project_id: str) -> str:
        return os.path.join(self.project_dir(project_id), "exports")

    def _active_path(self) -> str:
        return os.path.join(self.output_dir, LEGACY_RUNTIME_DIR, "active_project.json")

    def _workspace_path(self, meta: dict) -> str:
        relative = str(meta.get("workspace_rel", "") or "").strip()
        if relative:
            return os.path.join(self.output_dir, relative)
        return os.path.join(self.project_dir(meta["id"]), "book")

    def _runtime_path(self, meta: dict) -> str:
        relative = str(meta.get("runtime_rel", "") or "").strip()
        if relative:
            return os.path.join(self.output_dir, relative)
        return os.path.join(self.project_dir(meta["id"]), "runtime")

    def _load_meta(self, project_id: str) -> dict:
        meta = _read_json(self._meta_path(project_id), None)
        if not isinstance(meta, dict):
            raise ProjectError("项目不存在或项目配置文件损坏")
        meta.setdefault("id", project_id)
        return meta

    def _save_meta(self, meta: dict):
        meta["updated_at"] = meta.get("updated_at") or now_str()
        meta["updated_ts"] = float(meta.get("updated_ts") or time.time())
        _write_json(self._meta_path(meta["id"]), meta)

    def _new_meta(self, project_id: str, name: str, title: str = "") -> dict:
        stamp = time.time()
        return {
            "id": project_id,
            "name": name,
            "title": title,
            "genre": "",
            "synopsis": "",
            "created_at": now_str(),
            "updated_at": now_str(),
            "created_ts": stamp,
            "updated_ts": stamp,
            "workspace_rel": os.path.join(PROJECTS_DIR, project_id, "book"),
            "runtime_rel": os.path.join(PROJECTS_DIR, project_id, "runtime"),
            "storage_version": 2,
        }

    def _conversation_data(self, project_id: str) -> dict:
        data = _read_json(self.conversation_path(project_id), {})
        return data if isinstance(data, dict) else {}

    def _brief(self, project_id: str) -> dict:
        data = self._conversation_data(project_id)
        brief = data.get("brief", {})
        return brief if isinstance(brief, dict) else {}

    def _outline(self, project_id: str):
        data = _read_json(self.outline_path(project_id), None)
        return data if isinstance(data, dict) else None

    def _workspace_chapters(self, workspace: str) -> list:
        chapters_dir = os.path.join(workspace, CHAPTERS_DIR)
        if not os.path.isdir(chapters_dir):
            return []
        result = []
        for filename in os.listdir(chapters_dir):
            num = _chapter_num(filename)
            if num is None:
                continue
            path = os.path.join(chapters_dir, filename)
            try:
                content = self._read_chapter_file(path)[1]
                updated = os.path.getmtime(path)
            except OSError:
                continue
            result.append(
                {
                    "num": num,
                    "title": _title_from_filename(filename),
                    "content": content,
                    "word_count": count_chars(content),
                    "file": filename,
                    "path": path,
                    "updated": updated,
                }
            )
        result.sort(key=lambda item: item["num"])
        return result

    def _complete_files(self, workspace: str) -> list:
        final_dir = os.path.join(workspace, FINAL_DIR)
        if not os.path.isdir(final_dir):
            return []
        return [
            name
            for name in sorted(os.listdir(final_dir))
            if not name.startswith(".") and os.path.isfile(os.path.join(final_dir, name))
        ]

    def summary(self, project_id: str) -> dict:
        meta = self._load_meta(project_id)
        brief = self._brief(project_id)
        outline = self._outline(project_id) or {}
        workspace = self._workspace_path(meta)
        chapters = self._workspace_chapters(workspace)
        complete_files = self._complete_files(workspace)
        title = str(brief.get("title") or meta.get("title") or meta.get("name") or "").strip()
        synopsis = str(brief.get("synopsis") or meta.get("synopsis") or "").strip()
        genre = str(brief.get("genre") or meta.get("genre") or "").strip()
        planned = len(outline.get("chapters", []) or [])
        return {
            "id": project_id,
            "name": meta.get("name", ""),
            "title": title or "未命名项目",
            "genre": genre,
            "synopsis": synopsis,
            "planned_chapter_count": planned,
            "generated_chapter_count": len(chapters),
            "complete_files": complete_files,
            "has_outline": bool(outline and outline.get("chapters")),
            "ready": bool(str(brief.get("genre", "")).strip())
            and bool(str(brief.get("synopsis", "")).strip()),
            "updated_at": meta.get("updated_at", ""),
            "updated_ts": float(meta.get("updated_ts") or 0),
            "is_legacy": bool(meta.get("legacy_session_id") or meta.get("legacy_work_title")),
            "work_eligible": bool(chapters or complete_files),
        }

    def list(self) -> list:
        with self._lock:
            projects = []
            for name in os.listdir(self.projects_dir):
                if not self._valid_id(name):
                    continue
                if not os.path.exists(self._meta_path(name)):
                    continue
                try:
                    projects.append(self.summary(name))
                except ProjectError:
                    continue
            projects.sort(key=lambda item: (item["updated_ts"], item["id"]), reverse=True)
            return projects

    def list_projects(self) -> list:
        return self.list()

    def list_works(self) -> list:
        return [project for project in self.list() if project["work_eligible"]]

    def resolve(self, project_id_or_title: str) -> str:
        value = str(project_id_or_title or "").strip()
        if value and self._valid_id(value) and os.path.exists(self._meta_path(value)):
            return value
        target = value.strip("《》")
        for project in self.list():
            if project["title"].strip("《》") == target:
                return project["id"]
        raise ProjectError(f"找不到项目：{value or '未选择'}")

    def _select(self, project_id: str):
        self.current_id = project_id
        try:
            _write_json(self._active_path(), {"project_id": project_id})
        except OSError:
            pass

    def _ensure_project(self):
        projects = self.list()
        if projects:
            active = _read_json(self._active_path(), {}) or {}
            active_id = str(active.get("project_id", ""))
            if active_id and any(project["id"] == active_id for project in projects):
                self._select(active_id)
            else:
                self._select(projects[0]["id"])
            return
        self.create()

    # =========================================
    # 创建、打开、更新
    # =========================================
    def create(self, name: str = ""):
        with self._lock:
            project_id = uuid.uuid4().hex[:12]
            default_name = f"未命名项目 {len(self.list()) + 1}"
            meta = self._new_meta(project_id, (name or "").strip() or default_name)
            os.makedirs(self.project_dir(project_id), exist_ok=True)
            planner = OutlinePlanner(
                self.config,
                platform_guide=self.platform_guide,
                draft_path=self.conversation_path(project_id),
            )
            planner.meta["name"] = meta["name"]
            planner.meta["created_at"] = planner.meta["updated_at"] = now_str()
            planner._autosave()
            self._save_meta(meta)
            self._select(project_id)
            self.current = planner
            return planner, project_id

    def open(self, project_id: str, select: bool = True):
        with self._lock:
            meta = self._load_meta(project_id)
            conversation = self.conversation_path(project_id)
            if not os.path.exists(conversation):
                planner = OutlinePlanner(
                    self.config,
                    platform_guide=self.platform_guide,
                    draft_path=conversation,
                )
                planner.meta["name"] = meta.get("name", "")
                planner._autosave()
            else:
                planner = OutlinePlanner(
                    self.config,
                    platform_guide=self.platform_guide,
                    draft_path=conversation,
                )
            self.current = planner
            if select:
                self._select(project_id)
            return planner

    def select(self, project_id: str) -> dict:
        self.open(project_id)
        return self.summary(project_id)

    def ensure(self) -> str:
        if not self.current_id or not os.path.exists(self._meta_path(self.current_id)):
            self._ensure_project()
        return self.current_id

    def touch(self, project_id: str, planner=None):
        with self._lock:
            meta = self._load_meta(project_id)
            if planner is not None:
                brief = planner.brief or {}
                if str(brief.get("title", "")).strip():
                    meta["title"] = str(brief.get("title", "")).strip()
                if str(brief.get("genre", "")).strip():
                    meta["genre"] = str(brief.get("genre", "")).strip()
                if str(brief.get("synopsis", "")).strip():
                    meta["synopsis"] = str(brief.get("synopsis", "")).strip()
                if planner.meta.get("name"):
                    meta["name"] = planner.meta["name"]
            meta["updated_at"] = now_str()
            meta["updated_ts"] = time.time()
            self._save_meta(meta)

    def reset(self, project_id: str) -> dict:
        planner = self.open(project_id)
        planner.reset()
        self.touch(project_id, planner)
        return {"ok": True, "project": self.summary(project_id), "brief": planner.brief}

    # =========================================
    # 旧数据兼容迁移
    # =========================================
    def _legacy_sessions_dir(self) -> str:
        return os.path.join(self.output_dir, LEGACY_RUNTIME_DIR, "sessions")

    def _find_legacy_outline(self, title: str) -> str:
        book = sanitize_filename(title)
        direct = os.path.join(
            self.output_dir,
            LEGACY_RUNTIME_DIR,
            book,
            f"{book}_outline.json",
        )
        if os.path.exists(direct):
            return direct
        runtime = os.path.join(self.output_dir, LEGACY_RUNTIME_DIR)
        if not os.path.isdir(runtime):
            return ""
        for root, dirs, files in os.walk(runtime):
            dirs[:] = [name for name in dirs if name != "sessions"]
            for name in files:
                if not name.endswith("_outline.json"):
                    continue
                path = os.path.join(root, name)
                outline = _read_json(path, {}) or {}
                if str(outline.get("title", "")).strip("《》") == title.strip("《》"):
                    return path
        return ""

    def _legacy_workspace(self, title: str) -> str:
        if not title:
            return ""
        book = sanitize_filename(title)
        path = os.path.join(self.output_dir, book)
        return path if os.path.isdir(path) else ""

    def _copy_legacy_outline(self, project_id: str, legacy_path: str):
        outline = _read_json(legacy_path, None)
        if isinstance(outline, dict):
            _write_json(self.outline_path(project_id), outline)

    def _migrate_legacy(self):
        sessions_dir = self._legacy_sessions_dir()
        if os.path.isdir(sessions_dir):
            for filename in sorted(os.listdir(sessions_dir)):
                if not filename.endswith(".json"):
                    continue
                sid = filename[: -len(".json")]
                if not self._valid_id(sid) or os.path.exists(self._meta_path(sid)):
                    continue
                source = os.path.join(sessions_dir, filename)
                data = _read_json(source, None)
                if not isinstance(data, dict):
                    continue
                brief = data.get("brief", {}) or {}
                title = str(brief.get("title", "") or "").strip()
                meta = self._new_meta(
                    sid,
                    str((data.get("meta") or {}).get("name") or "旧构思项目"),
                    title=title,
                )
                meta["legacy_session_id"] = sid
                meta["title"] = title
                meta["genre"] = str(brief.get("genre", "") or "")
                meta["synopsis"] = str(brief.get("synopsis", "") or "")
                try:
                    stat_ts = os.path.getmtime(source)
                except OSError:
                    stat_ts = time.time()
                meta["created_ts"] = stat_ts
                meta["updated_ts"] = stat_ts
                meta["created_at"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(stat_ts)
                )
                meta["updated_at"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(stat_ts)
                )
                os.makedirs(self.project_dir(sid), exist_ok=True)
                _write_json(self.conversation_path(sid), data)

                legacy_outline = self._find_legacy_outline(title) if title else ""
                if legacy_outline:
                    self._copy_legacy_outline(sid, legacy_outline)
                legacy_workspace = self._legacy_workspace(title) if title else ""
                if legacy_workspace:
                    meta["workspace_rel"] = os.path.relpath(
                        legacy_workspace, self.output_dir
                    )
                    meta["runtime_rel"] = os.path.join(
                        LEGACY_RUNTIME_DIR, sanitize_filename(title)
                    )
                self._save_meta(meta)

        associated_titles = set()
        for name in os.listdir(self.projects_dir):
            if not self._valid_id(name) or not os.path.exists(self._meta_path(name)):
                continue
            meta = _read_json(self._meta_path(name), {}) or {}
            if meta.get("legacy_work_title"):
                associated_titles.add(str(meta["legacy_work_title"]))
            if meta.get("legacy_source_rel"):
                associated_titles.add(os.path.basename(str(meta["legacy_source_rel"])))
            relative = str(meta.get("workspace_rel", ""))
            if relative and not relative.startswith(PROJECTS_DIR):
                associated_titles.add(os.path.basename(relative))

        ignored = {LEGACY_RUNTIME_DIR, PROJECTS_DIR}
        for name in os.listdir(self.output_dir):
            if name in ignored or name.startswith("."):
                continue
            book_dir = os.path.join(self.output_dir, name)
            if not os.path.isdir(book_dir) or name in associated_titles:
                continue
            chapters = self._workspace_chapters(book_dir)
            complete_files = self._complete_files(book_dir)
            if not chapters and not complete_files:
                continue
            project_id = "legacywork_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:10]
            if os.path.exists(self._meta_path(project_id)):
                continue
            meta = self._new_meta(project_id, name, title=name)
            meta["legacy_work_title"] = name
            meta["workspace_rel"] = name
            meta["runtime_rel"] = os.path.join(LEGACY_RUNTIME_DIR, sanitize_filename(name))
            legacy_outline = self._find_legacy_outline(name)
            if legacy_outline:
                outline = _read_json(legacy_outline, {}) or {}
                meta["title"] = str(outline.get("title") or name)
                meta["genre"] = str(outline.get("genre") or "")
                meta["synopsis"] = str(outline.get("synopsis") or "")
                self._copy_legacy_outline(project_id, legacy_outline)
            latest = 0.0
            for item in chapters:
                latest = max(latest, float(item.get("updated") or 0))
            final_dir = os.path.join(book_dir, FINAL_DIR)
            if os.path.isdir(final_dir):
                for filename in complete_files:
                    try:
                        latest = max(latest, os.path.getmtime(os.path.join(final_dir, filename)))
                    except OSError:
                        pass
            meta["created_ts"] = latest or time.time()
            meta["updated_ts"] = latest or time.time()
            meta["created_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(meta["created_ts"])
            )
            meta["updated_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(meta["updated_ts"])
            )
            os.makedirs(self.project_dir(project_id), exist_ok=True)
            conversation = {
                "brief": {
                    "title": meta["title"],
                    "genre": meta["genre"],
                    "synopsis": meta["synopsis"],
                },
                "history": [],
                "meta": {
                    "name": name,
                    "created_at": meta["created_at"],
                    "updated_at": meta["updated_at"],
                },
            }
            _write_json(self.conversation_path(project_id), conversation)
            self._save_meta(meta)

        self._migrate_legacy_outlines_only()

    def _migrate_legacy_outlines_only(self):
        """把只有旧大纲、没有正文的构思也登记为项目。"""
        runtime_root = os.path.join(self.output_dir, LEGACY_RUNTIME_DIR)
        if not os.path.isdir(runtime_root):
            return
        for name in os.listdir(runtime_root):
            if name == "sessions":
                continue
            folder = os.path.join(runtime_root, name)
            if not os.path.isdir(folder):
                continue
            outline_path = ""
            for filename in os.listdir(folder):
                if filename.endswith("_outline.json"):
                    outline_path = os.path.join(folder, filename)
                    break
            if not outline_path:
                continue
            outline = _read_json(outline_path, {}) or {}
            title = str(outline.get("title") or name).strip() or name
            associated = False
            for project_id in os.listdir(self.projects_dir):
                if not self._valid_id(project_id):
                    continue
                meta_path = self._meta_path(project_id)
                if not os.path.exists(meta_path):
                    continue
                meta = _read_json(meta_path, {}) or {}
                relative = str(meta.get("workspace_rel", "") or "")
                same_title = (
                    os.path.basename(relative).strip("《》")
                    == title.strip("《》")
                    or (
                        meta.get("legacy_session_id")
                        and str(meta.get("title", "")).strip("《》")
                        == title.strip("《》")
                    )
                    or str(meta.get("legacy_outline_title", "")).strip("《》")
                    == title.strip("《》")
                    or os.path.basename(
                        str(meta.get("legacy_source_rel", "") or "")
                    ).strip("《》")
                    == title.strip("《》")
                )
                if same_title:
                    associated = True
                    break
            if associated:
                continue
            project_id = "legacyoutline_" + hashlib.md5(
                title.encode("utf-8")
            ).hexdigest()[:10]
            if os.path.exists(self._meta_path(project_id)):
                continue
            meta = self._new_meta(project_id, title, title=title)
            meta["legacy_outline_title"] = title
            meta["genre"] = str(outline.get("genre", "") or "")
            meta["synopsis"] = str(outline.get("synopsis", "") or "")
            try:
                stamp = os.path.getmtime(outline_path)
            except OSError:
                stamp = time.time()
            meta["created_ts"] = stamp
            meta["updated_ts"] = stamp
            meta["created_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(stamp)
            )
            meta["updated_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(stamp)
            )
            os.makedirs(self.project_dir(project_id), exist_ok=True)
            _write_json(self.outline_path(project_id), outline)
            _write_json(
                self.conversation_path(project_id),
                {
                    "brief": {
                        "title": title,
                        "genre": meta["genre"],
                        "synopsis": meta["synopsis"],
                    },
                    "history": [],
                    "meta": {
                        "name": title,
                        "created_at": meta["created_at"],
                        "updated_at": meta["updated_at"],
                    },
                },
            )
            self._save_meta(meta)

    # =========================================
    # 旧目录数据迁移到稳定项目目录
    # =========================================
    @staticmethod
    def _same_file(left: str, right: str) -> bool:
        try:
            if os.path.getsize(left) != os.path.getsize(right):
                return False
            with open(left, "rb") as first, open(right, "rb") as second:
                while True:
                    left_chunk = first.read(1024 * 1024)
                    right_chunk = second.read(1024 * 1024)
                    if left_chunk != right_chunk:
                        return False
                    if not left_chunk:
                        return True
        except OSError:
            return False

    def _merge_copy_tree(
        self,
        source: str,
        target: str,
        dry_run: bool,
    ) -> dict:
        result = {"copied": 0, "identical": 0, "conflicts": []}
        if not source or not os.path.isdir(source):
            return result
        source_root = os.path.abspath(source)
        target_root = os.path.abspath(target)
        if source_root == target_root:
            return result
        for root, dirs, files in os.walk(source_root):
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            relative = os.path.relpath(root, source_root)
            destination_dir = (
                target_root
                if relative == "."
                else os.path.join(target_root, relative)
            )
            if not dry_run:
                os.makedirs(destination_dir, exist_ok=True)
            for filename in files:
                if filename.startswith("."):
                    continue
                source_file = os.path.join(root, filename)
                destination_file = os.path.join(destination_dir, filename)
                if not os.path.isfile(source_file):
                    continue
                if not os.path.exists(destination_file):
                    result["copied"] += 1
                    if not dry_run:
                        os.makedirs(os.path.dirname(destination_file), exist_ok=True)
                        shutil.copy2(source_file, destination_file)
                    continue
                if self._same_file(source_file, destination_file):
                    result["identical"] += 1
                    continue
                result["conflicts"].append(
                    os.path.relpath(source_file, source_root)
                )
        return result

    @staticmethod
    def _path_within(path: str, parent: str) -> bool:
        resolved = os.path.abspath(path)
        root = os.path.abspath(parent)
        return resolved == root or resolved.startswith(root + os.sep)

    def migrate_legacy_storage(self, dry_run: bool = False) -> list:
        """把旧书名目录复制到项目稳定目录，保留旧目录作为备份。

        已经迁移或本就是新格式的项目会跳过。目标目录存在不同内容时，
        该项目会标记为冲突，不覆盖新文件，也不切换项目路径。
        """
        results = []
        with self._lock:
            for summary in self.list():
                project_id = summary["id"]
                meta = self._load_meta(project_id)
                workspace_rel = str(meta.get("workspace_rel", "") or "").strip()
                runtime_rel = str(meta.get("runtime_rel", "") or "").strip()
                modern_workspace = os.path.join(
                    PROJECTS_DIR, project_id, "book"
                )
                modern_runtime = os.path.join(
                    PROJECTS_DIR, project_id, "runtime"
                )
                if (
                    os.path.normpath(workspace_rel)
                    == os.path.normpath(modern_workspace)
                    and os.path.normpath(runtime_rel)
                    == os.path.normpath(modern_runtime)
                ):
                    if meta.get("storage_version") != 2 and not dry_run:
                        meta["storage_version"] = 2
                        meta["storage_migrated_at"] = now_str()
                        self._save_meta(meta)
                    continue

                source_workspace = (
                    os.path.join(self.output_dir, workspace_rel)
                    if workspace_rel
                    else ""
                )
                source_runtime = (
                    os.path.join(self.output_dir, runtime_rel)
                    if runtime_rel
                    else ""
                )
                if source_workspace and not self._path_within(
                    source_workspace, self.output_dir
                ):
                    results.append(
                        {
                            "project_id": project_id,
                            "title": summary["title"],
                            "status": "conflict",
                            "conflicts": ["旧作品路径超出 output 目录"],
                        }
                    )
                    continue
                if source_runtime and not self._path_within(
                    source_runtime, self.output_dir
                ):
                    results.append(
                        {
                            "project_id": project_id,
                            "title": summary["title"],
                            "status": "conflict",
                            "conflicts": ["旧运行目录超出 output 目录"],
                        }
                    )
                    continue

                target_workspace = os.path.join(
                    self.project_dir(project_id), "book"
                )
                target_runtime = os.path.join(
                    self.project_dir(project_id), "runtime"
                )
                workspace_result = self._merge_copy_tree(
                    source_workspace, target_workspace, dry_run
                )
                runtime_result = self._merge_copy_tree(
                    source_runtime, target_runtime, dry_run
                )
                conflicts = (
                    [
                        f"book/{path}"
                        for path in workspace_result["conflicts"]
                    ]
                    + [
                        f"runtime/{path}"
                        for path in runtime_result["conflicts"]
                    ]
                )
                entry = {
                    "project_id": project_id,
                    "title": summary["title"],
                    "source_workspace": workspace_rel,
                    "source_runtime": runtime_rel,
                    "target_workspace": modern_workspace,
                    "target_runtime": modern_runtime,
                    "files_copied": (
                        workspace_result["copied"] + runtime_result["copied"]
                    ),
                    "files_identical": (
                        workspace_result["identical"]
                        + runtime_result["identical"]
                    ),
                    "conflicts": conflicts,
                    "dry_run": bool(dry_run),
                }
                if conflicts:
                    entry["status"] = "conflict"
                    results.append(entry)
                    continue
                if dry_run:
                    entry["status"] = "would_migrate"
                    results.append(entry)
                    continue

                migrated_at = now_str()
                manifest = {
                    "version": 2,
                    "migrated_at": migrated_at,
                    "source_workspace": workspace_rel,
                    "source_runtime": runtime_rel,
                    "target_workspace": modern_workspace,
                    "target_runtime": modern_runtime,
                    "files_copied": entry["files_copied"],
                    "files_identical": entry["files_identical"],
                }
                _write_json(
                    os.path.join(self.project_dir(project_id), "migration.json"),
                    manifest,
                )
                meta["legacy_source_rel"] = workspace_rel
                meta["legacy_runtime_rel"] = runtime_rel
                meta["workspace_rel"] = modern_workspace
                meta["runtime_rel"] = modern_runtime
                meta["storage_version"] = 2
                meta["storage_migrated_at"] = migrated_at
                self._save_meta(meta)
                entry["status"] = "migrated"
                results.append(entry)
        return results

    # =========================================
    # 大纲与历史
    # =========================================
    def get_outline(self, project_id: str) -> dict:
        outline = self._outline(project_id)
        if outline is None:
            raise ProjectError("当前项目还没有大纲，请先在构思页生成大纲")
        return outline

    def _outline_history(self, project_id: str) -> list:
        data = _read_json(self.outline_history_path(project_id), {})
        if isinstance(data, list):
            return data
        records = data.get("records", []) if isinstance(data, dict) else []
        return records if isinstance(records, list) else []

    def _save_outline_history(self, project_id: str, records: list):
        records.sort(key=lambda item: item.get("created_ts", 0), reverse=True)
        _write_json(
            self.outline_history_path(project_id),
            {"version": 1, "records": records},
        )

    @staticmethod
    def _chapter_map(outline: dict) -> dict:
        result = {}
        for chapter in (outline or {}).get("chapters", []) or []:
            try:
                num = int(chapter.get("chapter_num", 0))
            except (TypeError, ValueError):
                continue
            result[num] = chapter
        return result

    def _outline_records(self, project_id: str, before: dict, after: dict, action: str):
        before_map = self._chapter_map(before)
        after_map = self._chapter_map(after)
        records = []
        created_ts = time.time()
        created_at = now_str()
        for num in sorted(set(before_map) | set(after_map)):
            old = copy.deepcopy(before_map.get(num) or {})
            new = copy.deepcopy(after_map.get(num) or {})
            if old == new:
                continue
            records.append(
                {
                    "id": uuid.uuid4().hex,
                    "type": "outline",
                    "action": action,
                    "project_id": project_id,
                    "chapter_num": num,
                    "created_at": created_at,
                    "created_ts": created_ts,
                    "before": old,
                    "after": new,
                }
            )
        return records

    def save_outline(self, project_id: str, outline: dict, action: str = "edit") -> dict:
        if not isinstance(outline, dict) or not (outline.get("chapters") or []):
            raise ProjectError("大纲内容不能为空，至少要保留章节列表")
        with self._lock:
            old = self._outline(project_id) or {}
            new = copy.deepcopy(outline)
            _write_json(self.outline_path(project_id), new)
            records = (
                self._outline_records(project_id, old, new, action)
                if old.get("chapters") or action != "generate"
                else []
            )
            if records:
                all_records = records + self._outline_history(project_id)
                self._save_outline_history(project_id, all_records)
            meta = self._load_meta(project_id)
            if str(new.get("title", "")).strip():
                meta["title"] = str(new.get("title", "")).strip()
            if str(new.get("genre", "")).strip():
                meta["genre"] = str(new.get("genre", "")).strip()
            if str(new.get("synopsis", "")).strip():
                meta["synopsis"] = str(new.get("synopsis", "")).strip()
            meta["updated_at"] = now_str()
            meta["updated_ts"] = time.time()
            self._save_meta(meta)
            return {"ok": True, "outline": new, "history_added": len(records)}

    def save_outline_chapter(self, project_id: str, chapter_num: int, chapter: dict) -> dict:
        if not isinstance(chapter, dict):
            raise ProjectError("章节大纲数据格式错误")
        outline = copy.deepcopy(self.get_outline(project_id))
        target = None
        for item in outline.get("chapters", []):
            try:
                if int(item.get("chapter_num", 0)) == int(chapter_num):
                    target = item
                    break
            except (TypeError, ValueError):
                continue
        if target is None:
            raise ProjectError(f"大纲中不存在第{chapter_num}章")
        merged = dict(target)
        for key, value in chapter.items():
            if key in ("chapter_num",):
                continue
            merged[key] = value
        merged["chapter_num"] = int(chapter_num)
        merged["title"] = str(merged.get("title", "")).strip() or f"第{chapter_num}章"
        merged["summary"] = str(merged.get("summary", "")).strip()
        merged["emotion"] = str(merged.get("emotion", "")).strip()
        events = merged.get("key_events", [])
        if isinstance(events, list):
            merged["key_events"] = [str(event).strip() for event in events if str(event).strip()]
        if "suggested_words" in merged:
            try:
                merged["suggested_words"] = int(merged["suggested_words"])
            except (TypeError, ValueError):
                merged["suggested_words"] = 2500
        target.update(merged)
        return self.save_outline(project_id, outline, action="edit")

    def replace_outline(self, project_id: str, outline: dict, action: str = "generate") -> dict:
        return self.save_outline(project_id, outline, action=action)

    def list_outline_history(self, project_id: str) -> list:
        records = self._outline_history(project_id)
        return [
            {
                key: copy.deepcopy(value)
                for key, value in record.items()
                if key not in ("project_id",)
            }
            for record in records
        ]

    def revert_outline(self, project_id: str, record_id: str) -> dict:
        with self._lock:
            records = self._outline_history(project_id)
            record = next((item for item in records if item.get("id") == record_id), None)
            if not record:
                raise ProjectError("找不到这条大纲修改记录")
            target = copy.deepcopy(record.get("before") or {})
            num = int(record.get("chapter_num", 0) or 0)
            if not target:
                raise ProjectError("这条记录没有可恢复的原大纲")
            outline = copy.deepcopy(self.get_outline(project_id))
            before_map = self._chapter_map(outline)
            current = copy.deepcopy(before_map.get(num) or {})
            replaced = False
            for index, chapter in enumerate(outline.get("chapters", [])):
                try:
                    if int(chapter.get("chapter_num", 0)) == num:
                        outline["chapters"][index] = target
                        replaced = True
                        break
                except (TypeError, ValueError):
                    continue
            if not replaced:
                raise ProjectError(f"当前大纲中已找不到第{num}章")
            _write_json(self.outline_path(project_id), outline)
            revert_record = {
                "id": uuid.uuid4().hex,
                "type": "outline",
                "action": "revert",
                "project_id": project_id,
                "chapter_num": num,
                "created_at": now_str(),
                "created_ts": time.time(),
                "before": current,
                "after": target,
                "reverted_record_id": record_id,
            }
            self._save_outline_history(project_id, [revert_record] + records)
            self.touch(project_id)
            return {
                "ok": True,
                "chapter": copy.deepcopy(target),
                "record_id": revert_record["id"],
            }

    # =========================================
    # 章节、修改记录与回退
    # =========================================
    @staticmethod
    def split_sentences(text: str) -> list:
        """按句末标点和换行切句，保留每句末尾的标点。"""
        normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
        pattern = re.compile(
            r"[^\n。！？!?；;…]+[。！？!?；;…]+[”’」』】）》」』]*|[^\n。！？!?；;…]+|[。！？!?；;…]+"
        )
        sentences = []
        for line in normalized.split("\n"):
            for match in pattern.finditer(line):
                value = match.group(0).strip()
                if value:
                    sentences.append(value)
        return sentences

    @classmethod
    def sentence_changes(cls, before: str, after: str) -> list:
        old_sentences = cls.split_sentences(before)
        new_sentences = cls.split_sentences(after)
        matcher = difflib.SequenceMatcher(None, old_sentences, new_sentences, autojunk=False)
        changes = []
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag == "equal":
                continue
            old_part = old_sentences[old_start:old_end]
            new_part = new_sentences[new_start:new_end]
            if tag == "replace" and len(old_part) == len(new_part):
                for old_text, new_text in zip(old_part, new_part):
                    if old_text != new_text:
                        changes.append({"before": old_text, "after": new_text})
                continue
            changes.append(
                {
                    "before": "".join(old_part).strip(),
                    "after": "".join(new_part).strip(),
                }
            )
        return changes

    def _chapter_files(self, project_id: str) -> dict:
        meta = self._load_meta(project_id)
        files = {}
        for chapter in self._workspace_chapters(self._workspace_path(meta)):
            files[chapter["num"]] = chapter
        return files

    def _outline_chapter(self, project_id: str, num: int) -> dict:
        outline = self._outline(project_id) or {}
        for chapter in outline.get("chapters", []) or []:
            try:
                if int(chapter.get("chapter_num", 0)) == int(num):
                    return chapter
            except (TypeError, ValueError):
                continue
        return {}

    @staticmethod
    def _read_chapter_file(path: str):
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        lines = raw.splitlines()
        header = lines[0].strip() if lines else ""
        content = "\n".join(lines[1:]).strip("\n") if len(lines) > 1 else ""
        return header, content

    def get_chapter(self, project_id: str, num: int) -> dict:
        num = int(num)
        files = self._chapter_files(project_id)
        info = files.get(num)
        outline_chapter = self._outline_chapter(project_id, num)
        if not info:
            if not outline_chapter:
                raise ProjectError(f"当前项目大纲中不存在第{num}章")
            return {
                "num": num,
                "title": str(outline_chapter.get("title", f"第{num}章")),
                "content": "",
                "word_count": 0,
                "generated": False,
            }
        return {
            "num": num,
            "title": info["title"],
            "content": info["content"],
            "word_count": count_chars(info["content"]),
            "generated": True,
            "updated_at": time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(info["updated"])
            ),
        }

    def project_detail(self, project_id: str) -> dict:
        summary = self.summary(project_id)
        outline = self._outline(project_id) or {}
        generated = self._chapter_files(project_id)
        chapters = []
        seen = set()
        for chapter in outline.get("chapters", []) or []:
            try:
                num = int(chapter.get("chapter_num", 0))
            except (TypeError, ValueError):
                continue
            file_info = generated.get(num)
            chapters.append(
                {
                    "num": num,
                    "title": str(chapter.get("title", f"第{num}章")),
                    "summary": str(chapter.get("summary", "")),
                    "generated": bool(file_info),
                    "word_count": file_info["word_count"] if file_info else 0,
                }
            )
            seen.add(num)
        for num, file_info in sorted(generated.items()):
            if num in seen:
                continue
            chapters.append(
                {
                    "num": num,
                    "title": file_info["title"],
                    "summary": "",
                    "generated": True,
                    "word_count": file_info["word_count"],
                }
            )
        chapters.sort(key=lambda item: item["num"])
        return {
            "project": summary,
            "outline": outline,
            "chapters": chapters,
            "complete_files": summary.get("complete_files", []),
        }

    def _chapter_history(self, project_id: str) -> list:
        data = _read_json(self.chapter_history_path(project_id), {})
        if isinstance(data, list):
            return data
        records = data.get("records", []) if isinstance(data, dict) else []
        return records if isinstance(records, list) else []

    def _save_chapter_history(self, project_id: str, records: list):
        records.sort(key=lambda item: item.get("created_ts", 0), reverse=True)
        _write_json(
            self.chapter_history_path(project_id),
            {"version": 1, "records": records},
        )

    def _chapter_record(
        self,
        project_id: str,
        num: int,
        title: str,
        before: str,
        after: str,
        action: str,
    ) -> dict:
        return {
            "id": uuid.uuid4().hex,
            "type": "chapter",
            "action": action,
            "project_id": project_id,
            "chapter_num": int(num),
            "chapter_title": title,
            "created_at": now_str(),
            "created_ts": time.time(),
            "changes": self.sentence_changes(before, after),
            "before_snapshot": before,
            "after_snapshot": after,
        }

    def _chapter_write_path(self, project_id: str, num: int, title: str) -> str:
        existing = self._chapter_files(project_id).get(int(num))
        if existing:
            return existing["path"]
        meta = self._load_meta(project_id)
        workspace = self._workspace_path(meta)
        chapters_dir = os.path.join(workspace, CHAPTERS_DIR)
        os.makedirs(chapters_dir, exist_ok=True)
        safe_title = sanitize_filename(title or f"第{num}章")
        return os.path.join(chapters_dir, f"第{num}章_{safe_title}.txt")

    def save_chapter(self, project_id: str, num: int, content: str) -> dict:
        num = int(num)
        if not self._outline_chapter(project_id, num) and num not in self._chapter_files(project_id):
            raise ProjectError(f"当前项目大纲中不存在第{num}章")
        existing = self._chapter_files(project_id).get(num)
        old_content = existing["content"] if existing else ""
        title = (
            existing["title"]
            if existing
            else str(self._outline_chapter(project_id, num).get("title") or f"第{num}章")
        )
        new_content = (content or "").strip("\n")
        if old_content == new_content:
            return {"ok": True, "changed": False, "word_count": count_chars(new_content)}
        path = self._chapter_write_path(project_id, num, title)
        header = f"第{num}章  {title}"
        _write_text(path, header + "\n\n" + new_content + "\n")
        record = self._chapter_record(
            project_id, num, title, old_content, new_content, "edit"
        )
        self._save_chapter_history(
            project_id, [record] + self._chapter_history(project_id)
        )
        self.touch(project_id)
        return {
            "ok": True,
            "changed": True,
            "word_count": count_chars(new_content),
            "record_id": record["id"],
        }

    def record_generated_chapter(
        self, project_id: str, num: int, before_content: str
    ) -> dict:
        current = self.get_chapter(project_id, num)
        after_content = current["content"]
        if before_content == after_content:
            return {"ok": True, "changed": False}
        record = self._chapter_record(
            project_id,
            num,
            current["title"],
            before_content,
            after_content,
            "generate",
        )
        self._save_chapter_history(
            project_id, [record] + self._chapter_history(project_id)
        )
        self.touch(project_id)
        return {"ok": True, "changed": True, "record_id": record["id"]}

    def list_chapter_history(self, project_id: str, num=None) -> list:
        records = self._chapter_history(project_id)
        if num not in (None, ""):
            records = [
                record
                for record in records
                if int(record.get("chapter_num", 0)) == int(num)
            ]
        return [
            {
                key: copy.deepcopy(value)
                for key, value in record.items()
                if key not in ("project_id", "before_snapshot", "after_snapshot")
            }
            for record in records
        ]

    def revert_chapter(self, project_id: str, record_id: str) -> dict:
        with self._lock:
            records = self._chapter_history(project_id)
            record = next((item for item in records if item.get("id") == record_id), None)
            if not record:
                raise ProjectError("找不到这条章节修改记录")
            num = int(record.get("chapter_num", 0) or 0)
            current = self.get_chapter(project_id, num)
            before = current["content"]
            restored = before
            apply_sentence = record.get("action") not in ("generate", "chapter_revert")
            changed = False
            if apply_sentence:
                conflicts = []
                for change in record.get("changes", []) or []:
                    original = str(change.get("before", "") or "")
                    modified = str(change.get("after", "") or "")
                    if not modified:
                        conflicts.append(change)
                        continue
                    count = restored.count(modified)
                    if count != 1:
                        conflicts.append(change)
                        continue
                    restored = restored.replace(modified, original, 1)
                    changed = True
                if conflicts:
                    restored = str(record.get("before_snapshot", ""))
                    changed = restored != before
            else:
                restored = str(record.get("before_snapshot", ""))
                changed = restored != before
            if not changed:
                return {
                    "ok": True,
                    "changed": False,
                    "content": restored,
                    "message": "当前内容已经与回退目标一致",
                }
            title = current["title"]
            path = self._chapter_write_path(project_id, num, title)
            _write_text(path, f"第{num}章  {title}\n\n{restored}\n")
            revert_record = self._chapter_record(
                project_id, num, title, before, restored, "chapter_revert"
            )
            revert_record["reverted_record_id"] = record_id
            self._save_chapter_history(
                project_id, [revert_record] + records
            )
            self.touch(project_id)
            return {
                "ok": True,
                "changed": True,
                "content": restored,
                "word_count": count_chars(restored),
                "record_id": revert_record["id"],
            }

    # =========================================
    # 生成器与导出
    # =========================================
    def generator(self, project_id: str) -> NovelGenerator:
        meta = self._load_meta(project_id)
        generator = NovelGenerator(self.config)
        generator.novel_dir = self._workspace_path(meta)
        generator.runtime_dir = self._runtime_path(meta)
        os.makedirs(generator.novel_dir, exist_ok=True)
        os.makedirs(generator.runtime_dir, exist_ok=True)
        return generator

    def _export_chapters(self, project_id: str) -> list:
        detail = self.project_detail(project_id)
        chapters = []
        for item in detail["chapters"]:
            if not item["generated"]:
                continue
            chapter = self.get_chapter(project_id, item["num"])
            chapters.append(chapter)
        return chapters

    def export(
        self,
        project_id: str,
        scope: str = "book",
        chapter_num=None,
        fmt: str = "txt",
    ) -> dict:
        summary = self.summary(project_id)
        fmt = str(fmt or "txt").lower()
        if fmt not in ("txt", "md", "docx"):
            raise ProjectError("导出格式仅支持 txt、md、docx")
        if scope == "chapter":
            chapter = self.get_chapter(project_id, int(chapter_num or 0))
            if not chapter["generated"]:
                raise ProjectError(f"第{chapter_num}章还没有正文，无法导出")
            chapters = [chapter]
            filename = f"{summary['title']}_{chapter['title']}.{fmt}"
        elif scope == "book":
            chapters = self._export_chapters(project_id)
            if not chapters:
                raise ProjectError("当前作品还没有可导出的章节")
            filename = f"{summary['title']}_完整版.{fmt}"
        else:
            raise ProjectError("未知的导出范围")
        filename = sanitize_filename(filename, max_len=140)
        path = os.path.join(self.exports_dir(project_id), filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if fmt == "docx":
            self._export_docx(path, summary, chapters, scope == "chapter")
        elif fmt == "md":
            self._export_markdown(path, summary, chapters, scope == "chapter")
        else:
            self._export_text(path, summary, chapters, scope == "chapter")
        return {
            "path": path,
            "filename": filename,
            "mime": {
                "txt": "text/plain; charset=utf-8",
                "md": "text/markdown; charset=utf-8",
                "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            }[fmt],
        }

    @staticmethod
    def _export_text(path: str, summary: dict, chapters: list, single: bool):
        with open(path, "w", encoding="utf-8") as f:
            if not single:
                f.write(f"《{summary['title']}》\n")
                if summary.get("genre"):
                    f.write(f"类型：{summary['genre']}\n")
                if summary.get("synopsis"):
                    f.write(f"简介：{summary['synopsis']}\n")
                f.write("\n" + "=" * 50 + "\n\n")
            for chapter in chapters:
                f.write(f"第{chapter['num']}章  {chapter['title']}\n\n")
                f.write(chapter["content"].rstrip())
                f.write("\n\n")

    @staticmethod
    def _export_markdown(path: str, summary: dict, chapters: list, single: bool):
        with open(path, "w", encoding="utf-8") as f:
            if not single:
                f.write(f"# 《{summary['title']}》\n\n")
                if summary.get("genre"):
                    f.write(f"- 类型：{summary['genre']}\n")
                if summary.get("synopsis"):
                    f.write(f"- 简介：{summary['synopsis']}\n")
                f.write("\n---\n\n")
            for chapter in chapters:
                f.write(f"## 第{chapter['num']}章  {chapter['title']}\n\n")
                for paragraph in chapter["content"].splitlines():
                    f.write((paragraph + "\n\n") if paragraph.strip() else "")

    @staticmethod
    def _export_docx(path: str, summary: dict, chapters: list, single: bool):
        try:
            from docx import Document
        except ImportError as exc:
            raise ProjectError("导出 DOCX 需要安装 python-docx") from exc
        document = Document()
        if not single:
            document.add_heading(f"《{summary['title']}》", level=0)
            if summary.get("genre"):
                document.add_paragraph(f"类型：{summary['genre']}")
            if summary.get("synopsis"):
                document.add_paragraph(f"简介：{summary['synopsis']}")
        for chapter in chapters:
            document.add_heading(f"第{chapter['num']}章  {chapter['title']}", level=1)
            for paragraph in chapter["content"].splitlines():
                if paragraph.strip():
                    document.add_paragraph(paragraph)
        document.save(path)
