"""小说创作工作台 Web 服务。

启动：python web_ui.py [--host 127.0.0.1] [--port 8765] [--open-browser]
"""

import argparse
import copy
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote

from config_manager import load_config
from generator import TaskStopped
from project_store import FINAL_DIR, ProjectError, ProjectStore
from utils import sanitize_filename

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(BASE_DIR, "web", "index.html")
FIND_REPLACE_JS_PATH = os.path.join(BASE_DIR, "web", "find_replace.js")
RUNTIME_DIR = ".runtime"

KIND_LABELS = {
    "outline": "大纲生成",
    "range": "章节范围生成",
    "all": "全书章节生成",
    "single": "单章生成",
    "merge": "合并完整版",
}


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def make_logger(task):
    def log(line):
        task["progress"].append(str(line).rstrip())

    return log


class TaskManager:
    """并发任务中心：每个任务独立线程运行，支持停止与重启恢复。"""

    def __init__(self, store_path: str = ""):
        self._tasks = {}
        self._lock = threading.Lock()
        self._seq = 0
        self._store_path = store_path
        if store_path:
            self._load()

    def _persist(self):
        if not self._store_path:
            return
        try:
            os.makedirs(os.path.dirname(self._store_path), exist_ok=True)
            with self._lock:
                data = {
                    task_id: {key: value for key, value in task.items() if key != "stop"}
                    for task_id, task in self._tasks.items()
                }
                temp = f"{self._store_path}.tmp-{threading.get_ident()}"
                with open(temp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(temp, self._store_path)
        except OSError:
            pass

    def _load(self):
        if not os.path.exists(self._store_path):
            return
        try:
            with open(self._store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for task_id, value in data.items():
            if not isinstance(value, dict):
                continue
            task = dict(value)
            task["stop"] = threading.Event()
            if task.get("status") == "running":
                task["status"] = "error"
                task["error"] = "服务重启导致任务中断，请在任务中心重新生成"
            self._tasks[task_id] = task
            try:
                self._seq = max(self._seq, int(task.get("seq", 0)))
            except (TypeError, ValueError):
                pass

    def submit(
        self,
        kind: str,
        title: str,
        fn,
        param=None,
        project_id: str = "",
    ) -> str:
        with self._lock:
            self._seq += 1
            task_id = f"t{self._seq}"
            task = {
                "id": task_id,
                "seq": self._seq,
                "kind": kind,
                "title": title,
                "project_id": project_id,
                "param": copy.deepcopy(param),
                "status": "running",
                "progress": [],
                "result": None,
                "error": "",
                "created_at": now_str(),
                "stop": threading.Event(),
            }
            self._tasks[task_id] = task
        self._persist()
        threading.Thread(target=self._run, args=(task_id, fn), daemon=True).start()
        return task_id

    def _run(self, task_id, fn):
        task = self._tasks[task_id]
        try:
            result = fn(task)
            if task["stop"].is_set():
                task["status"] = "stopped"
                task["error"] = "任务已手动停止"
            else:
                task["status"] = "done"
                task["result"] = result
        except TaskStopped:
            task["status"] = "stopped"
            task["error"] = "任务已手动停止"
        except Exception as exc:  # noqa: BLE001
            task["status"] = "error"
            task["error"] = str(exc)
        finally:
            self._persist()

    def stop(self, task_id: str) -> bool:
        task = self.get(task_id)
        if not task or task["status"] != "running":
            return False
        task["stop"].set()
        self._persist()
        return True

    def get(self, task_id: str):
        with self._lock:
            return self._tasks.get(task_id)

    def list(self, project_id: str = "") -> list:
        with self._lock:
            tasks = sorted(self._tasks.values(), key=lambda task: task["seq"], reverse=True)
        if project_id:
            tasks = [task for task in tasks if task.get("project_id") == project_id]
        return [
            {
                "id": task["id"],
                "kind": task["kind"],
                "kind_label": KIND_LABELS.get(task["kind"], task["kind"]),
                "title": task["title"],
                "project_id": task.get("project_id", ""),
                "status": task["status"],
                "result": task.get("result"),
                "error": task.get("error", ""),
                "progress_len": len(task.get("progress", [])),
                "created_at": task.get("created_at", ""),
            }
            for task in tasks
        ]

    def progress(self, task_id: str, since: int):
        task = self.get(task_id)
        if not task:
            return [], True, False
        lines = task["progress"][since:]
        return lines, task["status"] != "running", task["status"] == "done"


class PlannerSession:
    """工作台业务入口，名称保留用于兼容已有测试和调用。"""

    def __init__(self, config: dict):
        self.config = config
        self.projects = ProjectStore(config)
        # 兼容旧代码中通过 manager 访问项目/会话的写法。
        self.manager = self.projects
        output_dir = config.get("output", {}).get("directory", "output")
        self.tasks = TaskManager(
            store_path=os.path.join(output_dir, RUNTIME_DIR, "tasks.json")
        )
        self.output_dir = output_dir
        self._chat_locks = {}
        self._project_tasks = {}
        # 旧测试和部分调用使用这两个映射，保留为同一项目任务状态的别名。
        self._session_task = self._project_tasks
        self._book_tasks = {}
        self.projects.ensure()

    # =========================================
    # 项目与构思
    # =========================================
    def _task_running(self, task_id) -> bool:
        if not task_id:
            return False
        task = self.tasks.get(task_id)
        return bool(task and task["status"] == "running")

    def _project_task_running(self, project_id: str) -> bool:
        task_id = self._project_tasks.get(project_id)
        if not task_id:
            return False
        if self._task_running(task_id):
            return True
        self._project_tasks.pop(project_id, None)
        return False

    def _book_busy(self, book: str) -> bool:
        task_id = self._book_tasks.get(book)
        if not task_id:
            return False
        if self._task_running(task_id):
            return True
        self._book_tasks.pop(book, None)
        return False

    def _resolve_project(self, project_id: str = "", title: str = "") -> str:
        value = str(project_id or title or "").strip()
        if not value:
            return self.projects.ensure()
        try:
            return self.projects.resolve(value)
        except ProjectError:
            # 兼容测试或旧调用在服务启动后新增的旧输出目录。
            self.projects._migrate_legacy()
            return self.projects.resolve(value)

    def state(self, project_id: str = "") -> dict:
        project_id = self._resolve_project(project_id)
        planner = self.projects.open(project_id)
        projects = self.projects.list()
        project = self.projects.summary(project_id)
        return {
            "project": project,
            "projects": projects,
            # 旧页面测试仍使用 sessions 字段。
            "sessions": projects,
            "current_id": project_id,
            "brief": planner.brief,
            "ready": planner.ready,
            "history": planner.history,
            "history_len": len(planner.history),
            "stats": planner._stats_text(),
            "generating": self._project_task_running(project_id),
        }

    def chat(self, message: str, project_id: str = "") -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {
                "error": "当前项目正在生成内容，请稍后再聊；其他项目仍可正常使用"
            }
        lock = self._chat_locks.setdefault(project_id, threading.Lock())
        with lock:
            planner = self.projects.open(project_id, select=False)
            result = planner.respond(message)
            self.projects.touch(project_id, planner)
            result["project"] = self.projects.summary(project_id)
            result["projects"] = self.projects.list()
            return result

    def reset(self, project_id: str = "") -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能清空构思"}
        return self.projects.reset(project_id)

    def list_projects(self) -> dict:
        return {
            "projects": self.projects.list(),
            "current_id": self.projects.ensure(),
        }

    def create_project(self, name: str = "") -> dict:
        _planner, project_id = self.projects.create(name=name)
        return {
            "ok": True,
            "id": project_id,
            "project": self.projects.summary(project_id),
        }

    def switch_project(self, project_id: str) -> dict:
        project = self.projects.select(project_id)
        return {"ok": True, "id": project_id, "project": project}

    # 兼容旧会话接口名。
    def list_sessions(self) -> dict:
        return self.list_projects()

    def create_session(self, name: str = "") -> dict:
        result = self.create_project(name)
        result["id"] = result["id"]
        return result

    def switch_session(self, project_id: str) -> dict:
        return self.switch_project(project_id)

    # =========================================
    # 大纲
    # =========================================
    def get_outline(self, project_id_or_title: str) -> dict:
        project_id = self._resolve_project(project_id_or_title)
        return self.projects.get_outline(project_id)

    def save_outline(self, project_id_or_title: str, outline: dict) -> dict:
        project_id = self._resolve_project(project_id_or_title)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能编辑大纲"}
        return self.projects.save_outline(project_id, outline)

    def save_outline_chapter(
        self, project_id: str, chapter_num: int, chapter: dict
    ) -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能编辑大纲"}
        return self.projects.save_outline_chapter(project_id, chapter_num, chapter)

    def outline_history(self, project_id: str) -> dict:
        project_id = self._resolve_project(project_id)
        return {"records": self.projects.list_outline_history(project_id)}

    def revert_outline(self, project_id: str, record_id: str) -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能回退大纲"}
        return self.projects.revert_outline(project_id, record_id)

    def list_outlines(self) -> list:
        self.projects._migrate_legacy()
        return [
            {
                "id": item["id"],
                "title": item["title"],
                "genre": item["genre"],
                "synopsis": item["synopsis"],
                "chapters": item["planned_chapter_count"],
                "updated": item["updated_ts"],
            }
            for item in self.projects.list()
            if item["has_outline"]
        ]

    def start_outline(self, project_id: str = "") -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，请稍候"}
        planner = self.projects.open(project_id)
        if not planner.ready:
            return {"error": "题材和一句话梗概还未整理完整，请继续与 AI 构思"}
        project = self.projects.summary(project_id)
        task_id = self.tasks.submit(
            "outline",
            project["title"],
            self._make_outline_task(project_id),
            project_id=project_id,
        )
        self._project_tasks[project_id] = task_id
        self._book_tasks[sanitize_filename(project["title"])] = task_id
        return {"ok": True, "task_id": task_id}

    def _make_outline_task(self, project_id: str):
        def run(task):
            planner = self.projects.open(project_id, select=False)
            generator = self.projects.generator(project_id)
            outline, _plan, _generator = planner.generate_outline(
                log=make_logger(task),
                stop_check=task["stop"].is_set,
                generator=generator,
            )
            self.projects.touch(project_id, planner)
            self.projects.save_outline(project_id, outline, action="generate")
            self.projects.touch(project_id, planner)
            return {
                "text": f"《{outline.get('title')}》大纲已生成，共 {len(outline.get('chapters', []))} 章",
                "title": outline.get("title"),
                "chapters": len(outline.get("chapters", [])),
            }

        return run

    # =========================================
    # 章节生成
    # =========================================
    def project_detail(self, project_id: str) -> dict:
        project_id = self._resolve_project(project_id)
        return self.projects.project_detail(project_id)

    def start_range(
        self,
        project_id: str,
        start: int,
        end: int,
        overwrite: bool = False,
    ) -> dict:
        project_id = self._resolve_project(project_id)
        try:
            start = int(start)
            end = int(end)
        except (TypeError, ValueError):
            return {"error": "起始章和结束章必须是整数"}
        if start < 1 or end < 1 or start > end:
            return {"error": "章节范围无效，起始章必须不大于结束章"}
        if self._project_task_running(project_id):
            return {"error": "当前项目已有生成任务，请等待完成或先停止"}
        try:
            outline = self.projects.get_outline(project_id)
        except ProjectError as exc:
            return {"error": str(exc)}
        chapter_nums = set()
        for chapter in outline.get("chapters", []) or []:
            try:
                chapter_nums.add(int(chapter.get("chapter_num", 0)))
            except (TypeError, ValueError):
                continue
        missing = [num for num in range(start, end + 1) if num not in chapter_nums]
        if missing:
            return {"error": f"当前大纲中不存在第{missing[0]}章，无法按此范围生成"}
        existing = self.projects._chapter_files(project_id)
        conflicts = [num for num in range(start, end + 1) if num in existing]
        if conflicts and not overwrite:
            return {
                "error": f"第{conflicts[0]}章已有正文，请确认是否覆盖已有章节",
                "conflicts": conflicts,
            }
        project = self.projects.summary(project_id)
        params = {
            "start": start,
            "end": end,
            "overwrite": bool(overwrite),
        }
        task_id = self.tasks.submit(
            "range",
            project["title"],
            self._make_range_task(project_id, start, end, bool(overwrite)),
            param=params,
            project_id=project_id,
        )
        self._project_tasks[project_id] = task_id
        self._book_tasks[sanitize_filename(project["title"])] = task_id
        return {
            "ok": True,
            "task_id": task_id,
            "count": end - start + 1,
            "label": f"第 {start} 到 {end} 章，共 {end - start + 1} 章",
        }

    def _make_range_task(self, project_id: str, start: int, end: int, overwrite: bool):
        def run(task):
            outline = self.projects.get_outline(project_id)
            by_num = {}
            for chapter in outline.get("chapters", []) or []:
                try:
                    by_num[int(chapter.get("chapter_num", 0))] = chapter
                except (TypeError, ValueError):
                    continue
            existing = self.projects._chapter_files(project_id)
            if not overwrite:
                conflicts = [num for num in range(start, end + 1) if num in existing]
                if conflicts:
                    raise ValueError(f"第{conflicts[0]}章已有正文，未勾选覆盖")
            generator = self.projects.generator(project_id)
            generator.title = sanitize_filename(outline.get("title") or "未命名小说")
            generator.genre = str(outline.get("genre", "") or "")
            generator.synopsis = str(outline.get("synopsis", "") or "")
            generator.characters = outline.get("characters", []) or []
            generator.outline = outline.get("chapters", []) or []
            generator.outline_style = str(outline.get("style", "") or "")
            generator.outline_audience = str(outline.get("audience", "") or "")
            generator._log = make_logger(task)
            total = end - start + 1
            task["progress"].append(
                f"开始生成第 {start} 到 {end} 章，共 {total} 章"
            )
            for index, num in enumerate(range(start, end + 1), 1):
                if task["stop"].is_set():
                    raise TaskStopped("任务已停止")
                chapter_info = by_num.get(num)
                if not chapter_info:
                    raise ValueError(f"大纲中不存在第{num}章")
                task["progress"].append(f"章节进度 {index}/{total}：第{num}章")
                prior = existing.get(num)
                before_content = prior["content"] if prior else ""
                generator.generate_single_chapter(
                    chapter_info,
                    update_summary=True,
                    stop_check=task["stop"].is_set,
                )
                if before_content:
                    self.projects.record_generated_chapter(
                        project_id, num, before_content
                    )
                self.projects.touch(project_id)
            return {
                "text": f"《{outline.get('title')}》第 {start} 到 {end} 章生成完成",
                "title": outline.get("title"),
                "start": start,
                "end": end,
                "count": total,
            }

        return run

    def start_generate(
        self,
        kind: str,
        title: str,
        num=None,
        project_id: str = "",
        start=None,
        end=None,
        overwrite: bool = False,
    ) -> dict:
        if self._book_busy(sanitize_filename(title)):
            return {"error": f"《{title}》正在生成中，请稍候"}
        project_id = self._resolve_project(project_id, title)
        if kind == "all":
            outline = self.projects.get_outline(project_id)
            start = 1
            end = len(outline.get("chapters", []) or [])
        elif kind in ("single", "range"):
            if start is None:
                start = num
            if end is None:
                end = num
        else:
            return {"error": "未知的生成类型"}
        return self.start_range(project_id, start, end, overwrite=overwrite)

    def stop_task(self, task_id: str) -> dict:
        return {"ok": self.tasks.stop(task_id)}

    def restart_task(self, task_id: str) -> dict:
        task = self.tasks.get(task_id)
        if not task:
            return {"error": "任务不存在"}
        if task["status"] == "running":
            return {"error": "任务还在运行中，请先停止再重新生成"}
        if task["kind"] == "outline":
            return self.start_outline(task.get("project_id", ""))
        if task["kind"] in ("range", "single", "all"):
            params = task.get("param") or {}
            if isinstance(params, int):
                params = {"start": params, "end": params}
            return self.start_range(
                task.get("project_id", ""),
                int(params.get("start", 1)),
                int(params.get("end", 1)),
                overwrite=bool(params.get("overwrite", False)),
            )
        return {"error": "该任务暂不支持重新生成"}

    # =========================================
    # 章节编辑与历史
    # =========================================
    def get_chapter(self, project_id_or_title: str, num: int) -> dict:
        project_id = self._resolve_project(project_id_or_title)
        try:
            return self.projects.get_chapter(project_id, num)
        except ProjectError as exc:
            return {"error": str(exc)}

    def save_chapter(self, project_id_or_title: str, num: int, content: str) -> dict:
        project_id = self._resolve_project(project_id_or_title)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能编辑正文"}
        try:
            return self.projects.save_chapter(project_id, num, content)
        except ProjectError as exc:
            return {"error": str(exc)}

    def chapter_history(self, project_id: str, num=None) -> dict:
        project_id = self._resolve_project(project_id)
        return {"records": self.projects.list_chapter_history(project_id, num)}

    def revert_chapter(self, project_id: str, record_id: str) -> dict:
        project_id = self._resolve_project(project_id)
        if self._project_task_running(project_id):
            return {"error": "当前项目正在生成内容，暂不能回退正文"}
        try:
            return self.projects.revert_chapter(project_id, record_id)
        except ProjectError as exc:
            return {"error": str(exc)}

    # =========================================
    # 作品库与导出
    # =========================================
    def list_works(self) -> list:
        self.projects._migrate_legacy()
        return self.projects.list_works()

    def work_detail(self, project_id: str) -> dict:
        project_id = self._resolve_project(project_id)
        return self.projects.project_detail(project_id)

    def export(self, project_id: str, scope: str, chapter_num=None, fmt="txt") -> dict:
        project_id = self._resolve_project(project_id)
        return self.projects.export(project_id, scope, chapter_num, fmt)

    # 兼容旧页面和测试中的书名接口。
    def list_books(self) -> list:
        return [
            {
                "id": item["id"],
                "title": item["title"],
                "chapter_count": item["generated_chapter_count"],
                "complete_files": item["complete_files"],
                "has_outline": item["has_outline"],
                "updated": item["updated_ts"],
            }
            for item in self.list_works()
        ]

    def book_detail(self, title: str) -> dict:
        project_id = self._resolve_project(title)
        detail = self.projects.project_detail(project_id)
        return {
            "id": project_id,
            "title": detail["project"]["title"],
            "chapters": [
                {
                    "num": item["num"],
                    "title": item["title"],
                    "word_count": item["word_count"],
                }
                for item in detail["chapters"]
            ],
            "complete_files": detail["complete_files"],
            "has_outline": detail["project"]["has_outline"],
        }

    def _chapter_file(self, project_id_or_title: str, num: int) -> str:
        project_id = self._resolve_project(project_id_or_title)
        files = self.projects._chapter_files(project_id)
        return files.get(int(num), {}).get("path", "")

    def get_complete_file(self, project_id_or_title: str, filename: str) -> dict:
        project_id = self._resolve_project(project_id_or_title)
        if "/" in filename or "\\" in filename or filename.startswith("."):
            return {"error": "非法文件名"}
        meta = self.projects._load_meta(project_id)
        path = os.path.join(self.projects._workspace_path(meta), FINAL_DIR, filename)
        if not os.path.exists(path):
            return {"error": f"文件不存在：{filename}"}
        with open(path, "r", encoding="utf-8") as f:
            return {"filename": filename, "content": f.read()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: str, filename: str, mime: str):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError as exc:
            self._send_json({"error": str(exc)}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote(filename)}",
        )
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _serve_html(self):
        try:
            with open(HTML_PATH, "r", encoding="utf-8") as f:
                body = f.read().encode("utf-8")
        except OSError:
            self._send_json({"error": "web/index.html 不存在"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_javascript(self):
        try:
            with open(FIND_REPLACE_JS_PATH, "r", encoding="utf-8") as f:
                body = f.read().encode("utf-8")
        except OSError:
            self._send_json({"error": "web/find_replace.js 不存在"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _query(query: dict, key: str, default=""):
        values = query.get(key, [default])
        return values[0] if values else default

    def do_GET(self):
        path, _, raw_query = self.path.partition("?")
        query = parse_qs(raw_query)
        session = self.server.session
        try:
            if path in ("/", "/index.html"):
                self._serve_html()
            elif path == "/find_replace.js":
                self._serve_javascript()
            elif path == "/api/version":
                self._send_json({"version": 3, "projects_api": True, "history_api": True})
            elif path == "/api/projects":
                self._send_json(session.list_projects())
            elif path == "/api/state":
                self._send_json(
                    session.state(self._query(query, "project_id"))
                )
            elif path == "/api/outline":
                self._send_json(
                    session.get_outline(self._query(query, "project_id"))
                )
            elif path == "/api/outline/history":
                self._send_json(
                    session.outline_history(self._query(query, "project_id"))
                )
            elif path == "/api/project":
                self._send_json(
                    session.project_detail(self._query(query, "project_id"))
                )
            elif path == "/api/chapter":
                self._send_json(
                    session.get_chapter(
                        self._query(query, "project_id"),
                        int(self._query(query, "num", "0")),
                    )
                )
            elif path == "/api/chapter/history":
                num = self._query(query, "num", "")
                self._send_json(
                    session.chapter_history(
                        self._query(query, "project_id"),
                        int(num) if num else None,
                    )
                )
            elif path == "/api/works":
                self._send_json({"works": session.list_works()})
            elif path == "/api/work":
                self._send_json(
                    session.work_detail(self._query(query, "project_id"))
                )
            elif path == "/api/tasks":
                self._send_json(
                    {
                        "tasks": session.tasks.list(
                            self._query(query, "project_id")
                        )
                    }
                )
            elif path == "/api/tasks/progress":
                try:
                    since = int(self._query(query, "since", "0"))
                except ValueError:
                    since = 0
                lines, ended, ok = session.tasks.progress(
                    self._query(query, "id"), since
                )
                self._send_json({"lines": lines, "ended": ended, "ok": ok})
            elif path == "/api/export":
                result = session.export(
                    self._query(query, "project_id"),
                    self._query(query, "scope", "book"),
                    self._query(query, "num", ""),
                    self._query(query, "format", "txt"),
                )
                self._send_file(
                    result["path"], result["filename"], result["mime"]
                )
            else:
                self._send_json({"error": "not found"}, 404)
        except (ProjectError, ValueError, OSError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": str(exc)}, 500)

    def do_POST(self):
        data = self._read_json()
        path = self.path.split("?", 1)[0]
        session = self.server.session
        try:
            if path == "/api/projects":
                self._send_json(
                    session.create_project(str(data.get("name", "")).strip())
                )
            elif path == "/api/projects/select":
                self._send_json(
                    session.switch_project(str(data.get("project_id", "")).strip())
                )
            elif path == "/api/chat":
                message = str(data.get("message", "")).strip()
                if not message:
                    self._send_json({"error": "消息不能为空"}, 400)
                    return
                self._send_json(
                    session.chat(
                        message, str(data.get("project_id", "")).strip()
                    )
                )
            elif path == "/api/reset":
                self._send_json(
                    session.reset(str(data.get("project_id", "")).strip())
                )
            elif path == "/api/outline/start":
                self._send_json(
                    session.start_outline(
                        str(data.get("project_id", "")).strip()
                    )
                )
            elif path == "/api/outline/save":
                chapter = data.get("chapter")
                if not isinstance(chapter, dict):
                    raise ProjectError("章节大纲数据格式错误")
                self._send_json(
                    session.save_outline_chapter(
                        str(data.get("project_id", "")).strip(),
                        int(data.get("chapter_num", 0)),
                        chapter,
                    )
                )
            elif path == "/api/outline/revert":
                self._send_json(
                    session.revert_outline(
                        str(data.get("project_id", "")).strip(),
                        str(data.get("record_id", "")).strip(),
                    )
                )
            elif path == "/api/generate":
                self._send_json(
                    session.start_range(
                        str(data.get("project_id", "")).strip(),
                        data.get("start"),
                        data.get("end"),
                        overwrite=bool(data.get("overwrite", False)),
                    )
                )
            elif path == "/api/chapter/save":
                self._send_json(
                    session.save_chapter(
                        str(data.get("project_id", "")).strip(),
                        int(data.get("num", 0)),
                        str(data.get("content", "")),
                    )
                )
            elif path == "/api/chapter/revert":
                self._send_json(
                    session.revert_chapter(
                        str(data.get("project_id", "")).strip(),
                        str(data.get("record_id", "")).strip(),
                    )
                )
            elif path == "/api/tasks/stop":
                self._send_json(
                    session.stop_task(str(data.get("task_id", "")).strip())
                )
            elif path == "/api/tasks/restart":
                self._send_json(
                    session.restart_task(str(data.get("task_id", "")).strip())
                )
            else:
                self._send_json({"error": "not found"}, 404)
        except (ProjectError, ValueError, TypeError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            self._send_json({"error": str(exc)}, 500)


def main():
    parser = argparse.ArgumentParser(description="小说创作工作台")
    parser.add_argument("--host", default="", help="监听地址")
    parser.add_argument("--port", type=int, default=0, help="端口")
    parser.add_argument("--open-browser", action="store_true", help="启动后打开浏览器")
    args = parser.parse_args()

    config = load_config(os.path.join(BASE_DIR, "config.yaml"))
    web_config = config.get("web", {})
    host = args.host or web_config.get("host", "127.0.0.1")
    port = args.port or int(web_config.get("port", 8765))

    server = ThreadingHTTPServer((host, port), Handler)
    server.session = PlannerSession(config)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(f"小说创作工作台已启动：{url}")
    print("按 Ctrl+C 停止服务")
    if args.open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
