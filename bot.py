#!/usr/bin/env python3
"""
MultiBot Hosting Manager
Single-file Telegram bot for managing Python projects.

Requirements: python-telegram-bot>=22.4, psutil, python-dotenv, filelock
Python 3.14 compatible (PTB 22.4+ required for event loop fix)
"""

import os
import sys
import json
import asyncio
import logging
import shutil
import zipfile
import subprocess
import signal
import tempfile
import time
import uuid
import resource
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, List, Any
from functools import wraps

import psutil
from dotenv import load_dotenv
from filelock import FileLock, Timeout

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
from telegram.constants import ParseMode

# ============================================================
# CONFIGURATION
# ============================================================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "8225875663:AAEtXQt2VUQN31XmHItLXeRoihIDPQc2L4c").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "8020770709"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_PROJECTS = int(os.getenv("MAX_PROJECTS", "10"))
MAX_RAM_MB = int(os.getenv("MAX_RAM_MB", "3500"))
AUTO_RESTART = os.getenv("AUTO_RESTART", "true").lower() == "true"
MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "30"))

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "database"
PROJECTS_DIR = BASE_DIR / "projects"
LOGS_DIR = BASE_DIR / "logs"
BACKUPS_DIR = BASE_DIR / "backups"

for d in [DB_DIR, PROJECTS_DIR, LOGS_DIR, BACKUPS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOGS_DIR / "manager.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("MultiBot")
logging.getLogger("httpx").setLevel(logging.WARNING)

# ============================================================
# JSON DATABASE (Atomic, Locked, Recoverable)
# ============================================================

class JSONStore:
    """Thread/process-safe JSON database with atomic writes."""

    DEFAULTS = {
        "users": {"admins": [], "authorized": []},
        "projects": {"projects": {}},
        "settings": {
            "max_projects": MAX_PROJECTS,
            "max_upload_mb": MAX_UPLOAD_MB,
            "monitor_interval": MONITOR_INTERVAL,
            "auto_backup": True,
        },
        "activity": {"events": []},
        "dependencies": {"projects": {}},
    }

    def __init__(self, path: Path, default_key: str):
        self.path = path
        self.lock_path = path.with_suffix(".lock")
        self.default_key = default_key
        self._ensure()

    def _ensure(self):
        if not self.path.exists():
            self._write_atomic(self.DEFAULTS.get(self.default_key, {}))
            logger.info(f"Created default DB: {self.path.name}")

    def _read_raw(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError) as e:
            logger.error(f"DB corrupt/missing {self.path.name}: {e}")
            self._recover()
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)

    def _recover(self):
        bak = self.path.with_suffix(".bak")
        if bak.exists():
            logger.warning(f"Recovering {self.path.name} from backup")
            shutil.copy2(bak, self.path)
        else:
            logger.warning(f"Recreating {self.path.name} with defaults")
            self._write_atomic(self.DEFAULTS.get(self.default_key, {}))

    def _write_atomic(self, data: dict):
        tmp = self.path.with_suffix(".tmp")
        bak = self.path.with_suffix(".bak")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if self.path.exists():
            shutil.copy2(self.path, bak)
        os.replace(tmp, self.path)

    def read(self) -> dict:
        try:
            with FileLock(self.lock_path, timeout=5):
                return self._read_raw()
        except Timeout:
            logger.error(f"Lock timeout reading {self.path.name}")
            return self._read_raw()

    def write(self, data: dict):
        try:
            with FileLock(self.lock_path, timeout=5):
                self._write_atomic(data)
        except Timeout:
            logger.error(f"Lock timeout writing {self.path.name}")
            raise

    def update(self, key: str, value: Any):
        data = self.read()
        data[key] = value
        self.write(data)

    def append(self, key: str, item: Any, max_len: int = 500):
        data = self.read()
        arr = data.setdefault(key, [])
        arr.append(item)
        if len(arr) > max_len:
            arr[:] = arr[-max_len:]
        self.write(data)


class Database:
    def __init__(self):
        self.users = JSONStore(DB_DIR / "users.json", "users")
        self.projects = JSONStore(DB_DIR / "projects.json", "projects")
        self.settings = JSONStore(DB_DIR / "settings.json", "settings")
        self.activity = JSONStore(DB_DIR / "activity.json", "activity")
        self.dependencies = JSONStore(DB_DIR / "dependencies.json", "dependencies")


db = Database()

# ============================================================
# HELPERS
# ============================================================

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_activity(actor_id: int, action: str, detail: str = ""):
    db.activity.append("events", {
        "ts": now_iso(),
        "actor": actor_id,
        "action": action,
        "detail": detail[:200],
    })


def is_admin(user_id: int) -> bool:
    users = db.users.read()
    return user_id == OWNER_ID or user_id in users.get("admins", [])


def require_admin(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if not user or not is_admin(user.id):
            if update.callback_query:
                await update.callback_query.answer("⛔ Unauthorized", show_alert=True)
            elif update.message:
                await update.message.reply_text("⛔ Unauthorized access.")
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


def human_size(bytes_val: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_val < 1024:
            return f"{bytes_val:.1f} {unit}"
        bytes_val /= 1024
    return f"{bytes_val:.1f} TB"


def safe_project_name(name: str) -> str:
    return "".join(c for c in name if c.isalnum() or c in "-_ ").strip()[:40] or "project"


# ============================================================
# PROCESS MANAGER
# ============================================================

class ProcessManager:
    """Persistent process tracking with safe PID recovery after manager restart."""

    def __init__(self):
        self.processes: Dict[str, Any] = {}
        self.start_times: Dict[str, float] = {}
        self.recover_existing()

    @staticmethod
    def _valid_project_process(project_id: str, pid: int) -> bool:
        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return False
            record = db.projects.read().get("projects", {}).get(project_id)
            if not record:
                return False
            expected = str((PROJECTS_DIR / project_id / record.get("entry_file", "main.py")).resolve())
            cmdline = proc.cmdline()
            cwd = str(Path(proc.cwd()).resolve())
            return expected in cmdline and cwd == str((PROJECTS_DIR / project_id).resolve())
        except (psutil.Error, OSError, ValueError):
            return False

    def recover_existing(self):
        """Reconnect to child processes recorded before a manager restart."""
        data = db.projects.read()
        changed = False
        for project_id, record in data.get("projects", {}).items():
            pid = record.get("pid")
            if pid and self._valid_project_process(project_id, int(pid)):
                self.processes[project_id] = int(pid)
                try:
                    self.start_times[project_id] = psutil.Process(int(pid)).create_time()
                except psutil.Error:
                    self.start_times[project_id] = time.time()
                record["status"] = "running"
            elif record.get("status") == "running" or pid:
                record["status"] = "stopped"
                record["pid"] = None
                changed = True
        if changed:
            db.projects.write(data)

    def _pid(self, proc: Any) -> Optional[int]:
        if isinstance(proc, int):
            return proc if psutil.pid_exists(proc) else None
        return proc.pid if proc and proc.poll() is None else None

    def is_running(self, project_id: str) -> bool:
        proc = self.processes.get(project_id)
        pid = self._pid(proc) if proc is not None else None
        if not pid:
            return False
        return self._valid_project_process(project_id, pid)

    def start(self, project_id: str, project_dir: Path, entry_file: str) -> tuple[bool, str]:
        if self.is_running(project_id):
            return False, "Project is already running."
        if not project_dir.is_dir():
            return False, "Project folder not found."
        entry_rel = Path(entry_file)
        if entry_rel.is_absolute() or ".." in entry_rel.parts:
            return False, "Invalid entry file path."
        entry_path = (project_dir / entry_rel).resolve()
        if not entry_path.is_file() or not entry_path.is_relative_to(project_dir.resolve()):
            return False, f"Entry file not found or unsafe: {entry_file}"
        venv_python = project_dir / "venv" / "bin" / "python"
        if not venv_python.exists():
            return False, "Virtual environment not found. Install dependencies first."

        env = {
            "PATH": str(project_dir / "venv" / "bin") + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(project_dir),
            "TMPDIR": str(project_dir),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        # Optional per-project environment variables. Keep this file private.
        env_file = project_dir / ".env"
        if env_file.exists():
            try:
                for raw in env_file.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        key = key.strip()
                        if key and key.replace("_", "").isalnum():
                            env[key] = value.strip().strip("\"'")
            except OSError as exc:
                return False, f"Cannot read project .env: {exc}"

        log_file = LOGS_DIR / f"{project_id}.log"
        try:
            with open(log_file, "a", encoding="utf-8") as lf:
                proc = subprocess.Popen(
                    [str(venv_python), str(entry_path)], cwd=str(project_dir),
                    stdout=lf, stderr=subprocess.STDOUT, env=env,
                    start_new_session=True,
                )
            self.processes[project_id] = proc
            self.start_times[project_id] = time.time()
            self._update_db_status(project_id, "running", proc.pid)
            logger.info("Started %s (PID %s)", project_id, proc.pid)
            return True, f"Started. PID: {proc.pid}"
        except Exception as exc:
            logger.exception("Failed to start %s", project_id)
            return False, str(exc)

    def stop(self, project_id: str, timeout: int = 10) -> tuple[bool, str]:
        proc = self.processes.get(project_id)
        pid = self._pid(proc) if proc is not None else None
        if not pid:
            record = db.projects.read().get("projects", {}).get(project_id, {})
            saved_pid = record.get("pid")
            if saved_pid and self._valid_project_process(project_id, int(saved_pid)):
                pid = int(saved_pid)
            else:
                self.processes.pop(project_id, None)
                self.start_times.pop(project_id, None)
                self._update_db_status(project_id, "stopped", None)
                return False, "Project is not running."
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception as exc:
            logger.warning("Graceful stop failed for %s: %s", project_id, exc)
        try:
            psutil.Process(pid).wait(timeout=timeout)
        except (psutil.NoSuchProcess, psutil.TimeoutExpired):
            pass
        except psutil.Error:
            pass
        # Kill any remaining process group members if graceful shutdown timed out.
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self.processes.pop(project_id, None)
        self.start_times.pop(project_id, None)
        self._update_db_status(project_id, "stopped", None)
        logger.info("Stopped %s", project_id)
        return True, "Stopped."

    def restart(self, project_id: str, project_dir: Path, entry_file: str) -> tuple[bool, str]:
        self.stop(project_id)
        time.sleep(0.3)
        return self.start(project_id, project_dir, entry_file)

    def uptime(self, project_id: str) -> str:
        start = self.start_times.get(project_id)
        if not start:
            return "—"
        secs = max(0, int(time.time() - start))
        h, m, sec = secs // 3600, (secs % 3600) // 60, secs % 60
        return f"{h}h {m}m {sec}s"

    def _update_db_status(self, project_id: str, status: str, pid: Optional[int]):
        data = db.projects.read()
        projects = data.get("projects", {})
        if project_id in projects:
            projects[project_id]["status"] = status
            projects[project_id]["pid"] = pid
            projects[project_id]["updated_at"] = now_iso()
            db.projects.write(data)

    def cleanup_dead(self):
        for project_id in list(self.processes):
            if not self.is_running(project_id):
                self.processes.pop(project_id, None)
                self.start_times.pop(project_id, None)
                self._update_db_status(project_id, "stopped", None)


pm = ProcessManager()

# ============================================================
# DEPENDENCY MANAGER
# ============================================================

class DependencyManager:
    @staticmethod
    def create_venv(project_dir: Path) -> tuple[bool, str]:
        venv_dir = project_dir / "venv"
        if venv_dir.exists():
            return True, "venv already exists."
        try:
            result = subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode != 0:
                return False, result.stderr[:500]
            return True, "venv created."
        except Exception as e:
            return False, str(e)

    @staticmethod
    def install_requirements(project_dir: Path) -> tuple[bool, str]:
        req_file = project_dir / "requirements.txt"
        if not req_file.exists():
            return True, "No requirements.txt found."

        venv_pip = project_dir / "venv" / "bin" / "pip"
        if not venv_pip.exists():
            return False, "pip not found in venv."

        try:
            result = subprocess.run(
                [str(venv_pip), "install", "-r", str(req_file)],
                capture_output=True, text=True, timeout=600,
                cwd=str(project_dir),
            )
            if result.returncode != 0:
                return False, (result.stderr or result.stdout)[-800:]
            return True, "Dependencies installed."
        except subprocess.TimeoutExpired:
            return False, "Installation timed out (10 min)."
        except Exception as e:
            return False, str(e)

    @staticmethod
    def list_installed(project_dir: Path) -> str:
        venv_pip = project_dir / "venv" / "bin" / "pip"
        if not venv_pip.exists():
            return "venv not created."
        try:
            result = subprocess.run(
                [str(venv_pip), "list", "--format=columns"],
                capture_output=True, text=True, timeout=30,
            )
            return result.stdout[:3000]
        except Exception as e:
            return str(e)


dep_mgr = DependencyManager()

# ============================================================
# UPLOAD / ZIP HANDLER
# ============================================================

def validate_zip(zip_path: Path, max_size_mb: int) -> tuple[bool, str]:
    try:
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        if size_mb > max_size_mb:
            return False, f"File too large ({size_mb:.1f} MB > {max_size_mb} MB)."
        if not zipfile.is_zipfile(zip_path):
            return False, "Not a valid ZIP file."
        with zipfile.ZipFile(zip_path, "r") as zf:
            total = 0
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                parts = Path(name).parts
                mode = (info.external_attr >> 16) & 0o170000
                if name.startswith("/") or ".." in parts or mode == 0o120000:
                    return False, f"Unsafe ZIP entry: {info.filename}"
                if mode not in (0, 0o100000, 0o040000):
                    return False, f"Unsupported ZIP entry: {info.filename}"
                total += info.file_size
                if total > max_size_mb * 1024 * 1024 * 3:
                    return False, f"Extracted size too large: {human_size(total)}"
        return True, "OK"
    except Exception as exc:
        return False, str(exc)


def safe_extract(zip_path: Path, dest: Path):
    root = dest.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            target = (dest / name).resolve()
            if not target.is_relative_to(root):
                raise ValueError(f"Unsafe ZIP path: {info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def detect_entry(project_dir: Path) -> Optional[str]:
    """Find main Python entry file."""
    candidates = ["main.py", "bot.py", "app.py", "run.py", "start.py"]
    for c in candidates:
        if (project_dir / c).exists():
            return c
    # Any .py in root
    for f in project_dir.glob("*.py"):
        return f.name
    return None


def find_project_root(extract_dir: Path) -> Path:
    """If ZIP has single top-level folder, use it as project root."""
    items = [i for i in extract_dir.iterdir() if i.name not in ("__MACOSX", ".DS_Store")]
    if len(items) == 1 and items[0].is_dir():
        return items[0]
    return extract_dir


# ============================================================
# RESOURCE MONITOR
# ============================================================

class ResourceMonitor:
    @staticmethod
    def _cgroup_memory():
        """Return (used_bytes, limit_bytes) when Linux cgroup data is available."""
        candidates = [
            (Path("/sys/fs/cgroup/memory.current"), Path("/sys/fs/cgroup/memory.max")),
            (Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")),
        ]
        for used_file, limit_file in candidates:
            try:
                used = int(used_file.read_text().strip())
                raw_limit = limit_file.read_text().strip()
                limit = int(raw_limit) if raw_limit != "max" else 0
                if limit > 0 and limit < 1 << 60:
                    return used, limit
            except (OSError, ValueError):
                continue
        return None, None

    @staticmethod
    def get_stats() -> dict:
        mem = psutil.virtual_memory()
        c_used, c_limit = ResourceMonitor._cgroup_memory()
        if c_used is not None and c_limit is not None:
            ram_used = c_used // (1024 * 1024)
            ram_total = c_limit // (1024 * 1024)
            ram_percent = min(100.0, c_used * 100 / c_limit)
        else:
            ram_used = mem.used // (1024 * 1024)
            ram_total = mem.total // (1024 * 1024)
            ram_percent = mem.percent
        cpu = psutil.cpu_percent(interval=0.2)
        disk = psutil.disk_usage(str(BASE_DIR))
        projects = db.projects.read().get("projects", {})
        running = sum(1 for p in projects.values() if p.get("status") == "running")
        return {
            "ram_total_mb": ram_total, "ram_used_mb": ram_used,
            "ram_percent": ram_percent, "cpu_percent": cpu,
            "disk_total_gb": disk.total / (1024 ** 3),
            "disk_used_gb": disk.used / (1024 ** 3),
            "disk_percent": disk.percent, "total_projects": len(projects),
            "running": running, "stopped": len(projects) - running,
        }

    @staticmethod
    def can_start_new() -> tuple[bool, str]:
        stats = ResourceMonitor.get_stats()
        if stats["ram_used_mb"] > MAX_RAM_MB:
            return False, f"RAM limit exceeded ({stats['ram_used_mb']} MB > {MAX_RAM_MB} MB)."
        if stats["cpu_percent"] > 95:
            return False, f"CPU too high ({stats['cpu_percent']:.0f}%). Try again later."
        return True, "OK"


monitor = ResourceMonitor()

# ============================================================
# TELEGRAM UI
# ============================================================

def main_menu() -> InlineKeyboardMarkup:
    kb = [
        [InlineKeyboardButton("📤 Upload Project", callback_data="upload")],
        [InlineKeyboardButton("📁 My Projects", callback_data="list_projects")],
        [InlineKeyboardButton("🟢 Running", callback_data="running_projects"),
         InlineKeyboardButton("🔴 Stopped", callback_data="stopped_projects")],
        [InlineKeyboardButton("📊 Resource Monitor", callback_data="resources")],
        [InlineKeyboardButton("💾 Backup Manager", callback_data="backup_menu")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="settings_menu")],
        [InlineKeyboardButton("👥 Admin Management", callback_data="admin_menu")],
        [InlineKeyboardButton("📋 Activity Log", callback_data="activity_log")],
    ]
    return InlineKeyboardMarkup(kb)


def project_menu(project_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Start", callback_data=f"start:{project_id}"),
         InlineKeyboardButton("⏹ Stop", callback_data=f"stop:{project_id}")],
        [InlineKeyboardButton("🔄 Restart", callback_data=f"restart:{project_id}")],
        [InlineKeyboardButton("📦 Install Deps", callback_data=f"deps:{project_id}")],
        [InlineKeyboardButton("📄 Logs", callback_data=f"logs:{project_id}"),
         InlineKeyboardButton("🧹 Clear Logs", callback_data=f"clearlogs:{project_id}")],
        [InlineKeyboardButton("🗑 Delete Project", callback_data=f"delete:{project_id}")],
        [InlineKeyboardButton("🔙 Back", callback_data="main_menu")],
    ])


def dashboard_text() -> str:
    stats = monitor.get_stats()
    return (
        f"╔══════════════════════════╗\n"
        f"   **MULTIBOT HOSTING**\n"
        f"╠══════════════════════════╣\n"
        f"  Server: ONLINE\n"
        f"  RAM: {stats['ram_used_mb']/1024:.1f} GB / {stats['ram_total_mb']/1024:.1f} GB\n"
        f"  CPU: {stats['cpu_percent']:.0f}%\n"
        f"  Disk: {stats['disk_used_gb']:.1f} GB / {stats['disk_total_gb']:.1f} GB\n"
        f"╠══════════════════════════╣\n"
        f"  Total Projects: {stats['total_projects']}\n"
        f"  Running: {stats['running']}\n"
        f"  Stopped: {stats['stopped']}\n"
        f"╚══════════════════════════╝"
    )


# ============================================================
# TELEGRAM HANDLERS
# ============================================================

@require_admin
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    # Auto-register owner as admin on first run
    users = db.users.read()
    if user.id == OWNER_ID and user.id not in users.get("admins", []):
        users.setdefault("admins", []).append(user.id)
        db.users.write(users)
        logger.info(f"Owner {user.id} registered as admin.")

    await update.message.reply_text(
        dashboard_text(),
        reply_markup=main_menu(),
        parse_mode=ParseMode.MARKDOWN,
    )


@require_admin
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    try:
        if data == "main_menu":
            await query.edit_message_text(
                dashboard_text(), reply_markup=main_menu(), parse_mode=ParseMode.MARKDOWN
            )

        elif data == "upload":
            await query.edit_message_text(
                "📤 **Upload Project**\n\nSend me a `.zip` file containing your Python project.\n"
                f"Max size: {MAX_UPLOAD_MB} MB.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="main_menu")]]),
            )

        elif data == "list_projects":
            projects = db.projects.read().get("projects", {})
            if not projects:
                await query.edit_message_text("No projects yet.", reply_markup=main_menu())
                return
            kb = []
            for pid, p in list(projects.items())[:20]:
                icon = "🟢" if p.get("status") == "running" else "🔴"
                kb.append([InlineKeyboardButton(f"{icon} {p['name']}", callback_data=f"proj:{pid}")])
            kb.append([InlineKeyboardButton("🔙 Back", callback_data="main_menu")])
            await query.edit_message_text("📁 **Your Projects**", reply_markup=InlineKeyboardMarkup(kb))

        elif data == "running_projects":
            projects = db.projects.read().get("projects", {})
            running = {k: v for k, v in projects.items() if v.get("status") == "running"}
            if not running:
                await query.edit_message_text("No running projects.", reply_markup=main_menu())
                return
            kb = [[InlineKeyboardButton(f"🟢 {p['name']}", callback_data=f"proj:{pid}")] for pid, p in running.items()]
            kb.append([InlineKeyboardButton("🔙 Back", callback_data="main_menu")])
            await query.edit_message_text("🟢 **Running Projects**", reply_markup=InlineKeyboardMarkup(kb))

        elif data == "stopped_projects":
            projects = db.projects.read().get("projects", {})
            stopped = {k: v for k, v in projects.items() if v.get("status") != "running"}
            if not stopped:
                await query.edit_message_text("No stopped projects.", reply_markup=main_menu())
                return
            kb = [[InlineKeyboardButton(f"🔴 {p['name']}", callback_data=f"proj:{pid}")] for pid, p in stopped.items()]
            kb.append([InlineKeyboardButton("🔙 Back", callback_data="main_menu")])
            await query.edit_message_text("🔴 **Stopped Projects**", reply_markup=InlineKeyboardMarkup(kb))

        elif data.startswith("proj:"):
            pid = data.split(":", 1)[1]
            projects = db.projects.read().get("projects", {})
            p = projects.get(pid)
            if not p:
                await query.edit_message_text("Project not found.", reply_markup=main_menu())
                return
            status = p.get("status", "stopped")
            icon = "🟢" if status == "running" else "🔴"
            uptime = pm.uptime(pid) if status == "running" else "—"
            text = (
                f"{icon} **{p['name']}**\n"
                f"ID: `{pid}`\n"
                f"Status: {status}\n"
                f"PID: {p.get('pid') or '—'}\n"
                f"Uptime: {uptime}\n"
                f"Entry: `{p.get('entry_file', '?')}`\n"
                f"Created: {p.get('created_at', '?')[:10]}"
            )
            await query.edit_message_text(text, reply_markup=project_menu(pid), parse_mode=ParseMode.MARKDOWN)

        elif data.startswith("start:"):
            pid = data.split(":", 1)[1]
            projects = db.projects.read().get("projects", {})
            p = projects.get(pid)
            if not p:
                await query.answer("Project not found.", show_alert=True)
                return
            ok, msg = monitor.can_start_new()
            if not ok:
                await query.answer(msg, show_alert=True)
                return
            proj_dir = PROJECTS_DIR / pid
            success, result = pm.start(pid, proj_dir, p.get("entry_file", "main.py"))
            log_activity(user_id, "start", f"{pid}: {result}")
            await query.answer(result, show_alert=not success)
            # Refresh project view
            await callback_router(update, context) if False else None
            await query.edit_message_text(
                f"{'🟢' if success else '❌'} {p['name']}\n{result}",
                reply_markup=project_menu(pid),
            )

        elif data.startswith("stop:"):
            pid = data.split(":", 1)[1]
            success, result = pm.stop(pid)
            log_activity(user_id, "stop", f"{pid}: {result}")
            await query.answer(result, show_alert=not success)
            projects = db.projects.read().get("projects", {})
            p = projects.get(pid, {})
            await query.edit_message_text(
                f"🔴 {p.get('name', pid)}\n{result}",
                reply_markup=project_menu(pid),
            )

        elif data.startswith("restart:"):
            pid = data.split(":", 1)[1]
            projects = db.projects.read().get("projects", {})
            p = projects.get(pid)
            if not p:
                await query.answer("Not found.", show_alert=True)
                return
            success, result = pm.restart(pid, PROJECTS_DIR / pid, p.get("entry_file", "main.py"))
            log_activity(user_id, "restart", f"{pid}: {result}")
            await query.answer(result, show_alert=not success)
            await query.edit_message_text(
                f"{'🟢' if success else '❌'} {p['name']}\n{result}",
                reply_markup=project_menu(pid),
            )

        elif data.startswith("deps:"):
            pid = data.split(":", 1)[1]
            proj_dir = PROJECTS_DIR / pid
            await query.edit_message_text("⏳ Creating venv and installing dependencies...")
            ok1, msg1 = await asyncio.to_thread(dep_mgr.create_venv, proj_dir)
            ok2, msg2 = await asyncio.to_thread(dep_mgr.install_requirements, proj_dir)
            deps = db.dependencies.read()
            deps.setdefault("projects", {})[pid] = {
                "last_install": now_iso(),
                "success": ok1 and ok2,
                "message": (msg1 + "\n" + msg2)[:1000],
            }
            db.dependencies.write(deps)
            log_activity(user_id, "install_deps", f"{pid}: {'OK' if ok1 and ok2 else 'FAIL'}")
            text = f"📦 **Dependency Install**\n\nvenv: {msg1}\ninstall: {msg2}"
            await query.edit_message_text(
                text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data=f"proj:{pid}")]])
            )

        elif data.startswith("logs:"):
            pid = data.split(":", 1)[1]
            log_file = LOGS_DIR / f"{pid}.log"
            if not log_file.exists():
                await query.edit_message_text("No logs yet.", reply_markup=project_menu(pid))
                return
            content = log_file.read_text(encoding="utf-8", errors="replace")[-3500:]
            await query.edit_message_text(
                f"📄 **Logs: {pid}**\n```\n{content}\n```",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data=f"proj:{pid}")]]),
                parse_mode=ParseMode.MARKDOWN,
            )

        elif data.startswith("clearlogs:"):
            pid = data.split(":", 1)[1]
            log_file = LOGS_DIR / f"{pid}.log"
            if log_file.exists():
                log_file.write_text("", encoding="utf-8")
            await query.answer("Logs cleared.")
            log_activity(user_id, "clear_logs", pid)

        elif data.startswith("delete:"):
            pid = data.split(":", 1)[1]
            pm.stop(pid)
            proj_dir = PROJECTS_DIR / pid
            if proj_dir.exists():
                shutil.rmtree(proj_dir, ignore_errors=True)
            data_db = db.projects.read()
            data_db.get("projects", {}).pop(pid, None)
            db.projects.write(data_db)
            log_activity(user_id, "delete", pid)
            await query.edit_message_text(f"🗑 Project `{pid}` deleted.", reply_markup=main_menu())

        elif data == "resources":
            stats = monitor.get_stats()
            text = (
                f"📊 **Resource Monitor**\n\n"
                f"🧠 RAM: {stats['ram_used_mb']} MB / {stats['ram_total_mb']} MB ({stats['ram_percent']}%)\n"
                f"⚡ CPU: {stats['cpu_percent']:.1f}%\n"
                f"💾 Disk: {stats['disk_used_gb']:.1f} GB / {stats['disk_total_gb']:.1f} GB ({stats['disk_percent']}%)\n\n"
                f"📁 Projects: {stats['total_projects']} (🟢 {stats['running']} / 🔴 {stats['stopped']})"
            )
            await query.edit_message_text(
                text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="resources"), InlineKeyboardButton("🔙 Back", callback_data="main_menu")]])
            )

        elif data == "backup_menu":
            kb = [
                [InlineKeyboardButton("💾 Backup All Now", callback_data="do_backup_all")],
                [InlineKeyboardButton("📋 List Backups", callback_data="list_backups")],
                [InlineKeyboardButton("🔙 Back", callback_data="main_menu")],
            ]
            await query.edit_message_text("💾 **Backup Manager**", reply_markup=InlineKeyboardMarkup(kb))

        elif data == "do_backup_all":
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = BACKUPS_DIR / f"full_{ts}.zip"
            with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for db_file in DB_DIR.glob("*.json"):
                    zf.write(db_file, f"database/{db_file.name}")
                for proj in PROJECTS_DIR.iterdir():
                    if proj.is_dir():
                        for f in proj.rglob("*"):
                            if f.is_file() and "venv" not in f.parts:
                                zf.write(f, f"projects/{proj.name}/{f.relative_to(proj)}")
            size = human_size(backup_path.stat().st_size)
            await query.answer(f"Backup created: {size}")
            log_activity(user_id, "backup", str(backup_path.name))

        elif data == "list_backups":
            backups = sorted(BACKUPS_DIR.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]
            if not backups:
                await query.edit_message_text("No backups.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="backup_menu")]]))
                return
            text = "📋 **Recent Backups**\n\n" + "\n".join(
                f"• `{b.name}` — {human_size(b.stat().st_size)}" for b in backups
            )
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="backup_menu")]]), parse_mode=ParseMode.MARKDOWN)

        elif data == "settings_menu":
            settings = db.settings.read()
            text = (
                f"⚙️ **Settings**\n\n"
                f"Max Projects: {settings.get('max_projects', MAX_PROJECTS)}\n"
                f"Max Upload: {settings.get('max_upload_mb', MAX_UPLOAD_MB)} MB\n"
                f"Monitor Interval: {settings.get('monitor_interval', MONITOR_INTERVAL)}s\n"
                f"Auto Backup: {settings.get('auto_backup', True)}"
            )
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="main_menu")]]), parse_mode=ParseMode.MARKDOWN)

        elif data == "admin_menu":
            users = db.users.read()
            admins = users.get("admins", [])
            text = f"👥 **Admin Management**\n\nOwner: `{OWNER_ID}`\n\nAdmins:\n" + "\n".join(f"• `{a}`" for a in admins)
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="main_menu")]]), parse_mode=ParseMode.MARKDOWN)

        elif data == "activity_log":
            events = db.activity.read().get("events", [])[-15:]
            lines = [f"• {e['ts'][:19]} | {e['action']} | {e['detail'][:40]}" for e in reversed(events)]
            text = "📋 **Recent Activity**\n\n" + ("\n".join(lines) if lines else "No activity yet.")
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="main_menu")]]), parse_mode=ParseMode.MARKDOWN)

    except Exception as e:
        logger.exception("Callback error")
        await query.edit_message_text(f"❌ Error: {e}", reply_markup=main_menu())


@require_admin
async def handle_zip_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not (doc.file_name or "").lower().endswith(".zip"):
        await update.message.reply_text("❌ Please send a .zip file.")
        return

    # Enforce project limit
    stats = monitor.get_stats()
    settings = db.settings.read()
    if stats["total_projects"] >= settings.get("max_projects", MAX_PROJECTS):
        await update.message.reply_text("❌ Max projects limit reached.")
        return

    size_mb = (doc.file_size or 0) / (1024 * 1024)
    if size_mb > MAX_UPLOAD_MB:
        await update.message.reply_text(f"❌ File too large ({size_mb:.1f} MB).")
        return

    await update.message.reply_text("⏳ Downloading and validating ZIP...")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mb_upload_"))
    zip_path = tmp_dir / "upload.zip"
    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(str(zip_path))

        valid, msg = validate_zip(zip_path, MAX_UPLOAD_MB)
        if not valid:
            await update.message.reply_text(f"❌ Invalid ZIP: {msg}")
            return

        project_id = f"project_{uuid.uuid4().hex[:8]}"
        extract_tmp = tmp_dir / "extracted"
        extract_tmp.mkdir()
        safe_extract(zip_path, extract_tmp)

        root = find_project_root(extract_tmp)
        entry = detect_entry(root)
        if not entry:
            await update.message.reply_text("❌ No Python entry file found (main.py, bot.py, etc.).")
            return

        dest = PROJECTS_DIR / project_id
        shutil.move(str(root), str(dest))

        project_name = safe_project_name(doc.file_name.replace(".zip", ""))
        projects = db.projects.read()
        projects.setdefault("projects", {})[project_id] = {
            "id": project_id,
            "name": project_name,
            "status": "stopped",
            "pid": None,
            "entry_file": entry,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        db.projects.write(projects)
        log_activity(update.effective_user.id, "upload", project_id)

        await update.message.reply_text(
            f"✅ **Upload Successful**\n\n"
            f"Name: {project_name}\n"
            f"ID: `{project_id}`\n"
            f"Entry: `{entry}`\n\n"
            f"Next: Install dependencies, then Start.",
            reply_markup=project_menu(project_id),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as e:
        logger.exception("Upload failed")
        await update.message.reply_text(f"❌ Upload error: {e}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@require_admin
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.", reply_markup=main_menu())


# ============================================================
# BACKGROUND MONITOR
# ============================================================

async def monitor_loop(app: Application):
    while True:
        try:
            await asyncio.sleep(MONITOR_INTERVAL)
            pm.cleanup_dead()
            stats = monitor.get_stats()
            # Alert owner if RAM high
            if stats["ram_used_mb"] > MAX_RAM_MB:
                try:
                    await app.bot.send_message(
                        OWNER_ID,
                        f"⚠️ **RAM Warning**\nUsed: {stats['ram_used_mb']} MB / Limit: {MAX_RAM_MB} MB",
                        parse_mode=ParseMode.MARKDOWN,
                    )
                except Exception:
                    pass
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Monitor loop error")


# ============================================================
# MAIN
# ============================================================

def main():
    if not BOT_TOKEN or OWNER_ID <= 0:
        print("ERROR: Set BOT_TOKEN and OWNER_ID in .env")
        sys.exit(1)

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.Document.ZIP, handle_zip_upload))

    async def post_init(application: Application):
        application.create_task(monitor_loop(application))
        logger.info("MultiBot started.")

    app.post_init = post_init

    logger.info("Starting polling...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()