# -*- coding: utf-8 -*-
"""自动清理：内存到阈值就释放，垃圾到阈值就清掉，不需要再问。

两个巡检节奏：
- 内存每 20 秒看一次占用率，超过阈值且距上次释放超过 5 分钟就动手；
- 垃圾每 15 分钟估算一次白名单目录体积，超过阈值就清默认安全项。
所有动作写进 auto_log.json，界面上能看到「刚刚自动做了什么」。
"""
import json
import os
import threading
import time

import psutil

from . import memory, prefs, scan

LOG_FILE = os.path.join(prefs.DIR, "auto_log.json")
MEM_COOLDOWN = 300
JUNK_INTERVAL = 900
MEM_INTERVAL = 20
LOG_LIMIT = 30

_state = {
    "mem_free_at": 0.0,
    "junk_free_at": 0.0,
    "junk_size": 0,
    "junk_checked": 0.0,
    "last": None,
}
_thread = None
_lock = threading.Lock()


def _read_log():
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _push(kind, text, size=0):
    rows = _read_log()
    rows.insert(0, {"kind": kind, "text": text, "size": size,
                    "time": time.strftime("%m-%d %H:%M")})
    rows = rows[:LOG_LIMIT]
    try:
        os.makedirs(prefs.DIR, exist_ok=True)
        with open(LOG_FILE, "w", encoding="utf-8") as fp:
            json.dump(rows, fp, ensure_ascii=False)
    except Exception:
        pass
    _state["last"] = rows[0] if rows else None
    return rows


def log():
    return _read_log()


def clear_log():
    try:
        os.remove(LOG_FILE)
    except FileNotFoundError:
        pass
    except Exception:
        pass
    _state["last"] = None
    return []


def estimate_junk(budget=5.0):
    """只统计绿色安全项，限时收敛，避免拖慢系统。"""
    total = 0
    started = time.time()
    for cat in scan.CATEGORIES:
        if cat.get("risk") != "safe" or not cat.get("default", False):
            continue
        if cat.get("key") == "recycle":
            continue       # 回收站不算自动清理的垃圾，也不参与阈值判断
        if cat.get("admin") and not scan.winapi.is_admin():
            continue
        for path in scan._paths(cat["globs"]):
            if time.time() - started > budget:
                return total
            if not path or not os.path.exists(path):
                continue
            try:
                size, _ = scan.dir_size(path, budget=1.0)
                total += size
            except Exception:
                continue
    return total


def run_memory(reason="占用偏高"):
    methods = ["working_set", "file_cache"]
    if scan.winapi.is_admin():
        methods.append("standby")
    try:
        result = memory.free(methods)
    except Exception as exc:
        _push("mem", "自动释放失败：%s" % exc)
        return False
    freed = result.get("freed", 0)
    if freed < 32 * 1024 * 1024:
        _state["mem_free_at"] = time.time()
        return None
    stats = {}
    try:
        from . import monitor
        old = monitor.load_stats()
        stats = monitor.save_stats(mem_freed=old.get("mem_freed", 0) + freed)
    except Exception:
        pass
    _push("mem", "内存%s，自动释放 %s" % (reason, human(freed)), freed)
    _state["mem_free_at"] = time.time()
    return {"freed": freed, "text": human(freed)}


def run_junk(limit_mb=0, reason="垃圾达到阈值"):
    # 回收站里有用户主动删除的文件，自动清理绝不碰
    cats = [c for c in scan.CATEGORIES
            if c.get("risk") == "safe" and c.get("default", False)
            and c.get("key") != "recycle"]
    if not cats:
        return False
    freed = files = 0
    names = []
    for cat in cats:
        try:
            data = scan.clean(cat)
        except Exception:
            continue
        if data.get("size"):
            freed += data["size"]
            files += data.get("files", 0)
            names.append(cat["name"])
        if cat["key"] in ("user_temp", "sys_temp"):
            try:
                for path in scan._paths(cat["globs"]):
                    scan.cleanup_empty_dirs(path)
            except Exception:
                pass
    if freed <= 0:
        return None
    try:
        from . import monitor
        old = monitor.load_stats()
        monitor.save_stats(released=old.get("released", 0) + freed,
                           cleaned_at=time.strftime("%Y-%m-%d %H:%M"),
                           runs=old.get("runs", 0) + 1)
    except Exception:
        pass
    text = "%s，自动清理 %s（%d 个文件）" % (reason, human(freed), files)
    _push("junk", text, freed)
    _state["junk_free_at"] = time.time()
    _state["junk_size"] = 0
    return {"freed": freed, "files": files, "text": human(freed)}


def human(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.2f %s") % (size, unit)
        size /= 1024.0
    return "%.2f GB" % size


def status():
    cfg = prefs.load()
    return {
        "prefs": prefs.public(),
        "version": 1,
        "junk_size": _state["junk_size"],
        "junk_size_text": human(_state["junk_size"]),
        "junk_checked": _state["junk_checked"],
        "mem_percent": psutil.virtual_memory().percent,
        "last": _state["last"],
        "log": _read_log(),
        "enabled": bool(cfg.get("auto_junk") or cfg.get("auto_mem")),
    }


def _loop(is_busy):
    _state["junk_checked"] = time.time()
    while True:
        try:
            cfg = prefs.load()
            busy = False
            try:
                busy = bool(is_busy())
            except Exception:
                busy = False

            if cfg.get("auto_mem"):
                pct = psutil.virtual_memory().percent
                thr = int(cfg.get("mem_pct") or 85)
                if pct >= thr and time.time() - _state["mem_free_at"] > MEM_COOLDOWN and not busy:
                    run_memory("占用 %d%%" % pct)

            if cfg.get("auto_junk"):
                due = time.time() - _state["junk_checked"] > JUNK_INTERVAL
                if due and not busy:
                    size = estimate_junk()
                    _state["junk_size"] = size
                    _state["junk_checked"] = time.time()
                    thr = int(cfg.get("junk_mb") or 800) * 1024 * 1024
                    if size >= thr and time.time() - _state["junk_free_at"] > MEM_COOLDOWN:
                        run_junk(reason="垃圾 %s" % human(size))
            time.sleep(MEM_INTERVAL)
        except Exception:
            time.sleep(MEM_INTERVAL)


def start(is_busy):
    global _thread
    with _lock:
        if _thread and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, args=(is_busy,), daemon=True)
        _thread.start()
