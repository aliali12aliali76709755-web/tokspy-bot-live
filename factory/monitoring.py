import os
import time
import logging
from typing import Dict, Any, Optional

try:
    import psutil
except ImportError:
    psutil = None

log = logging.getLogger("factory.monitoring")

_SERVER_START_TIME = time.time()


def get_server_metrics() -> Dict[str, Any]:
    """Retrieve host server CPU, Memory, and Disk utilization."""
    if not psutil:
        return {
            "available": False,
            "cpu_percent": 0.0,
            "ram_total_mb": 0,
            "ram_used_mb": 0,
            "ram_percent": 0.0,
            "disk_total_gb": 0.0,
            "disk_free_gb": 0.0,
            "disk_percent": 0.0,
            "uptime_seconds": int(time.time() - _SERVER_START_TIME),
        }

    try:
        cpu = psutil.cpu_percent(interval=0.1)
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(os.path.abspath("."))
        uptime = int(time.time() - _SERVER_START_TIME)

        return {
            "available": True,
            "cpu_percent": round(cpu, 1),
            "ram_total_mb": round(vm.total / (1024 * 1024), 1),
            "ram_used_mb": round(vm.used / (1024 * 1024), 1),
            "ram_percent": round(vm.percent, 1),
            "disk_total_gb": round(disk.total / (1024 * 1024 * 1024), 1),
            "disk_free_gb": round(disk.free / (1024 * 1024 * 1024), 1),
            "disk_percent": round(disk.percent, 1),
            "uptime_seconds": uptime,
        }
    except Exception as e:
        log.warning("Could not read server metrics: %s", e)
        return {
            "available": False,
            "error": str(e),
            "uptime_seconds": int(time.time() - _SERVER_START_TIME)
        }


def get_process_metrics(pid: Optional[int]) -> Dict[str, Any]:
    """Check if process is alive and return its resource consumption."""
    if not pid or not psutil:
        return {"alive": False, "memory_mb": 0.0, "cpu_percent": 0.0}

    try:
        if not psutil.pid_exists(pid):
            return {"alive": False, "memory_mb": 0.0, "cpu_percent": 0.0}

        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return {"alive": False, "memory_mb": 0.0, "cpu_percent": 0.0}

        mem = proc.memory_info().rss / (1024 * 1024)
        return {
            "alive": True,
            "memory_mb": round(mem, 1),
            "cpu_percent": round(proc.cpu_percent(interval=0.05), 1),
            "create_time": proc.create_time()
        }
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return {"alive": False, "memory_mb": 0.0, "cpu_percent": 0.0}
    except Exception as e:
        log.warning("Process metric error for PID %s: %s", pid, e)
        return {"alive": False, "memory_mb": 0.0, "cpu_percent": 0.0}


def format_uptime(seconds: int) -> str:
    """Format seconds into readable Arabic duration (e.g. 2 يوم و 5 ساعة و 12 دقيقة)."""
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days > 0:
        parts.append(f"{days} يوم")
    if hours > 0:
        parts.append(f"{hours} ساعة")
    if minutes > 0:
        parts.append(f"{minutes} دقيقة")
    if not parts:
        parts.append(f"{secs} ثانية")
    return " و ".join(parts)
