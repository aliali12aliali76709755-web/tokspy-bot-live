import sys
import os
import time
import subprocess
import logging
from pathlib import Path
from typing import Dict, Tuple, Optional, List

try:
    import psutil
except ImportError:
    psutil = None

from factory.config import ROOT, LOGS_DIR
from factory.database_manager import (
    sync_get_bot,
    sync_update_bot_status,
    sync_get_all_bots,
    async_get_bot,
    async_update_bot_status,
    async_get_all_bots,
)

log = logging.getLogger("factory.runtime")

ACTIVE_PROCESSES: Dict[int, subprocess.Popen] = {}


def _get_master_bot_id() -> Optional[int]:
    """Return the primary BOT_TOKEN bot ID running directly in this host process."""
    tok = os.environ.get("BOT_TOKEN", "").strip()
    if ":" in tok:
        prefix = tok.split(":", 1)[0].strip()
        if prefix.isdigit():
            return int(prefix)
    return None


def is_pid_alive(pid: Optional[int]) -> bool:
    """Check whether a given PID is currently alive and running."""
    if not pid:
        return False
    if psutil:
        try:
            if not psutil.pid_exists(pid):
                return False
            p = psutil.Process(pid)
            return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False
    else:
        # Fallback check
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False


def is_instance_running(bot_id: int) -> bool:
    """Check if bot instance is actively executing."""
    proc = ACTIVE_PROCESSES.get(bot_id)
    if proc:
        if proc.poll() is None:
            return True
        else:
            del ACTIVE_PROCESSES[bot_id]

    bot = sync_get_bot(bot_id)
    if bot and bot.get("pid"):
        return is_pid_alive(bot.get("pid"))
    return False


def start_instance(bot_id: int) -> Tuple[bool, str]:
    """Start a child bot instance in an independent background process."""
    master_id = _get_master_bot_id()
    if master_id and int(bot_id) == master_id:
        return False, "هذا البوت يعمل بالفعل كبوت رئيسي على الخادم"
    if is_instance_running(bot_id):
        return True, "البوت قيد التشغيل بالفعل"

    bot = sync_get_bot(bot_id)
    if not bot:
        return False, f"لم يتم العثور على البوت {bot_id} في قاعدة البيانات"

    cmd = [
        sys.executable,
        "-m",
        "factory.instance_runner",
        "--bot-id",
        str(bot_id)
    ]

    log_path = LOGS_DIR / f"bot_{bot_id}.log"
    log_file = open(log_path, "a", encoding="utf-8")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=log_file,
            stderr=log_file,
            env=os.environ.copy()
        )
        ACTIVE_PROCESSES[bot_id] = proc
        sync_update_bot_status(bot_id, "running", pid=proc.pid)
        log.info("Spawned bot process %s with PID %s", bot_id, proc.pid)

        # Give process a moment to verify it didn't immediately crash on startup
        time.sleep(1.5)
        exit_code = proc.poll()
        if exit_code is not None:
            sync_update_bot_status(bot_id, "error", pid=None, error_message=f"Process exited on startup with code {exit_code}")
            return False, f"توقف البوت فور تشغيله بكود خروج {exit_code}. راجع السجل لمعرفة السبب."

        return True, "تم تشغيل البوت بنجاح 🟢"
    except Exception as e:
        log.error("Failed to spawn bot process %s: %s", bot_id, e)
        sync_update_bot_status(bot_id, "error", pid=None, error_message=str(e))
        return False, f"فشل تشغيل عملية البوت: {e}"


def stop_instance(bot_id: int) -> Tuple[bool, str]:
    """Gracefully terminate a child bot instance."""
    proc = ACTIVE_PROCESSES.get(bot_id)
    bot = sync_get_bot(bot_id)
    pid = proc.pid if proc else (bot.get("pid") if bot else None)

    terminated = False

    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
            terminated = True
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
            terminated = True
        except Exception as e:
            log.warning("Error terminating process for bot %s: %s", bot_id, e)

    if not terminated and pid and is_pid_alive(pid):
        try:
            if psutil:
                p = psutil.Process(pid)
                p.terminate()
                p.wait(timeout=4)
            else:
                os.kill(pid, 15)
            terminated = True
        except Exception:
            try:
                if psutil:
                    psutil.Process(pid).kill()
                else:
                    os.kill(pid, 9)
                terminated = True
            except Exception:
                pass

    if bot_id in ACTIVE_PROCESSES:
        del ACTIVE_PROCESSES[bot_id]

    sync_update_bot_status(bot_id, "stopped", pid=None)
    log.info("Bot %s successfully stopped", bot_id)
    return True, "تم إيقاف البوت بنجاح 🔴"


def restart_instance(bot_id: int) -> Tuple[bool, str]:
    """Restart a child bot instance."""
    stop_instance(bot_id)
    time.sleep(1.0)
    return start_instance(bot_id)


def read_instance_logs(bot_id: int, max_lines: int = 30) -> str:
    """Read the latest log entries for a given bot instance."""
    log_path = LOGS_DIR / f"bot_{bot_id}.log"
    if not log_path.exists():
        return "لا يوجد سجل تشغيل متاح لهذا البوت بعد."

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            if not lines:
                return "سجل التشغيل فارغ حالياً."
            tail = lines[-max_lines:]
            clean_tail = []
            for line in tail:
                # Mask any sensitive keys if accidentally printed
                masked = line.replace(os.environ.get("MONGO_URL", ""), "mongodb://[REDACTED]")
                clean_tail.append(masked)
            return "".join(clean_tail)
    except Exception as e:
        return f"تعذر قراءة ملف السجل: {e}"


def restore_active_instances() -> int:
    """Auto-restore all bots that were marked active/running on server startup."""
    log.info("Checking for registered bots to restore on startup...")
    master_id = _get_master_bot_id()
    bots = sync_get_all_bots()
    restored_count = 0
    for bot in bots:
        bot_id = bot.get("bot_id")
        if master_id and bot_id == master_id:
            log.info("Skipping child auto-restore for bot_id=%s (already running as host master).", bot_id)
            continue
        should_run = bot.get("status") == "running" or bot.get("auto_restart", True)
        if should_run and bot_id:
            log.info("Auto-restoring bot instance: %s (@%s)", bot.get("name"), bot.get("username"))
            ok, msg = start_instance(bot_id)
            if ok:
                restored_count += 1
            else:
                log.warning("Could not restore bot %s: %s", bot_id, msg)
    log.info("Auto-restored %s active bot instance(s).", restored_count)
    return restored_count


def watchdog_cycle() -> List[int]:
    """Verify health of all running bots and auto-recover any crashed instances."""
    master_id = _get_master_bot_id()
    bots = sync_get_all_bots()
    recovered = []
    for bot in bots:
        bot_id = bot.get("bot_id")
        if master_id and bot_id == master_id:
            continue
        status = bot.get("status")
        auto_restart = bot.get("auto_restart", True)

        if status == "running" and bot_id:
            if not is_instance_running(bot_id):
                log.warning("Watchdog detected Bot %s (@%s) crashed or stopped unexpectedly!", bot_id, bot.get("username"))
                if auto_restart:
                    log.info("Watchdog auto-restarting Bot %s...", bot_id)
                    ok, _ = start_instance(bot_id)
                    if ok:
                        recovered.append(bot_id)
                else:
                    sync_update_bot_status(bot_id, "error", pid=None, error_message="Process crashed unexpectedly")
    return recovered


def start_all_instances() -> Tuple[int, int]:
    """Start all registered bots."""
    bots = sync_get_all_bots()
    success = 0
    failed = 0
    for b in bots:
        bot_id = b.get("bot_id")
        if bot_id:
            ok, _ = start_instance(bot_id)
            if ok:
                success += 1
            else:
                failed += 1
    return success, failed


def stop_all_instances() -> int:
    """Stop all running bots."""
    bots = sync_get_all_bots()
    stopped = 0
    for b in bots:
        bot_id = b.get("bot_id")
        if bot_id and is_instance_running(bot_id):
            stop_instance(bot_id)
            stopped += 1
    return stopped
