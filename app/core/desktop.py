# -*- coding: utf-8 -*-
"""桌面整理：按文件类型归类，全过程留痕，可一键还原。

设计说明：本模块的整理链路（扫描 → 预览方案 → 事务执行 → 崩溃恢复 →
历史回滚）参考了 DeskBox 项目（https://github.com/Tianyu199509/DeskBox，
GPL-3.0）的桌面整理工程设计，并结合本项目的 Python 技术栈与 Windows 7
兼容要求重新实现，未直接复制其 C# 源码。依据 GPL-3.0，本文件作为衍生
作品同样以 GPL-3.0 发布，版权与许可条款详见根目录 LICENSE。
"""
import json
import os
import re
import shutil
import time

from . import store, winapi

CATEGORIES = [
    ("文档", {".doc", ".docx", ".pdf", ".txt", ".md", ".rtf", ".xls", ".xlsx",
             ".csv", ".ppt", ".pptx", ".wps", ".et", ".dps", ".epub", ".ofd"}),
    ("图片", {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".heic",
             ".tif", ".tiff", ".psd", ".raw", ".cr2", ".nraw"}),
    ("视频", {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".rmvb", ".ts",
             ".webm", ".m4v"}),
    ("音频", {".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".wma", ".ape"}),
    ("压缩包", {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".iso", ".cab"}),
    ("安装包", {".exe", ".msi", ".msix", ".appx", ".apk", ".dmg", ".pkg"}),
    ("快捷方式", {".lnk", ".url"}),
    ("代码", {".py", ".js", ".ts", ".java", ".c", ".cpp", ".h", ".cs", ".go",
             ".rs", ".json", ".xml", ".html", ".css", ".sql", ".sh", ".ps1"}),
]
OTHER = "其他"

SKIP_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}
SKIP_PREFIX = ("~$", "~wrl", ".~lock")
LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "QingHeClean", "desktop")
MANAGED_FILE = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                            "QingHeClean", "managed_dirs.json")
# 整理进行中的崩溃日志：任何物理移动之前先落盘，中断后下次启动可回滚
PENDING_FILE = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                            "QingHeClean", "organize_pending.json")
HISTORY_CAP = 15  # 整理历史最多保留多少份


def _load_managed():
    """读青禾自己创建并管理的分类文件夹清单。"""
    data = store.read_json(MANAGED_FILE, default={"paths": []})
    if not isinstance(data, dict):
        return []
    paths = data.get("paths", [])
    return [p for p in paths if isinstance(p, str)]


def _save_managed(paths):
    store.write_json(MANAGED_FILE, {"paths": paths})


def desktop_path():
    return winapi.known_folder("desktop", "Desktop")


def _category_of(ext):
    ext = ext.lower()
    for name, exts in CATEGORIES:
        if ext in exts:
            return name
    return OTHER


def _unique(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    index = 2
    while True:
        candidate = "%s (%d)%s" % (stem, index, ext)
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _reserve_path(dst, reserved):
    """同一批文件里给目标路径去重，已占用就换名字，返回可用路径并登记。"""
    if dst not in reserved and not os.path.exists(dst):
        reserved.add(dst)
        return dst
    stem, ext = os.path.splitext(dst)
    index = 2
    while True:
        candidate = "%s (%d)%s" % (stem, index, ext)
        if candidate not in reserved and not os.path.exists(candidate):
            reserved.add(candidate)
            return candidate
        index += 1


def _iter_desktop_files(desktop, include_shortcuts):
    """扫一遍桌面，逐个返回可整理文件的信息，目录和系统文件跳过。"""
    try:
        entries = list(os.scandir(desktop))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name
            if name.lower() in SKIP_FILES or name.startswith(SKIP_PREFIX):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        category = _category_of(os.path.splitext(name)[1])
        if category == "快捷方式" and not include_shortcuts:
            continue
        yield {"name": name, "src": entry.path, "category": category,
               "size": st.st_size, "mtime": st.st_mtime}


def _source_intact(src, size, mtime):
    """移动前确认源文件还在，且大小、修改时间和扫描时一致。"""
    if not src or os.path.isdir(src):
        return False
    try:
        st = os.stat(src)
    except OSError:
        return False
    return st.st_size == size and abs(st.st_mtime - mtime) < 0.001


def _dst_matches(dst, size, mtime):
    """撤销前确认目标路径上的文件大小、修改时间仍与整理时一致。

    用户后来改过或替换过的文件不匹配，就不去动它。
    """
    if not dst or not os.path.exists(dst) or os.path.isdir(dst):
        return False
    if size is None or mtime is None:
        return True  # 缺少身份信息的旧记录，不拦
    try:
        st = os.stat(dst)
    except OSError:
        return False
    return st.st_size == size and abs(st.st_mtime - float(mtime)) < 0.001


def build_plan(include_shortcuts=True):
    """只做方案，不移动任何文件。返回按分类分组的完整清单。"""
    desktop = desktop_path()
    reserved = set()
    groups = {}
    order = [n for n, _ in CATEGORIES] + [OTHER]
    total = 0
    total_size = 0
    for info in _iter_desktop_files(desktop, include_shortcuts):
        category = info["category"]
        target_dir = os.path.join(desktop, category)
        dst = _reserve_path(os.path.join(target_dir, info["name"]), reserved)
        group = groups.setdefault(category, {"category": category,
                                             "target_dir": target_dir,
                                             "count": 0, "size": 0,
                                             "items": []})
        group["count"] += 1
        group["size"] += info["size"]
        group["items"].append({"name": info["name"], "src": info["src"],
                                "dst": dst, "size": info["size"],
                                "mtime": info["mtime"]})
        total += 1
        total_size += info["size"]
    grouped = sorted(groups.values(),
                     key=lambda g: order.index(g["category"])
                     if g["category"] in order else 99)
    plan_id = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
    return {"plan_id": plan_id, "desktop": desktop, "groups": grouped,
            "total": total, "total_size": total_size}


def has_pending():
    return os.path.exists(PENDING_FILE)


def _register_existing(desktop):
    """名字恰好是分类名的存量文件夹，补登记为管理目录。"""
    managed = _load_managed()
    cat_names = [n for n, _ in CATEGORIES] + [OTHER]
    for cname in cat_names:
        p = os.path.join(desktop, cname)
        if os.path.isdir(p) and p not in managed:
            managed.append(p)
    _save_managed(managed)


def _cap_history():
    """历史超过上限就删掉最旧的，避免文件无限增长。"""
    if not os.path.isdir(LOG_DIR):
        return
    names = sorted([n for n in os.listdir(LOG_DIR) if n.endswith(".json")],
                   reverse=True)
    for name in names[HISTORY_CAP:]:
        try:
            os.remove(os.path.join(LOG_DIR, name))
        except OSError:
            pass


def _write_history(desktop, items):
    """把本次整理写成增强格式历史，记录每项大小和修改时间，供撤销校验。"""
    os.makedirs(LOG_DIR, exist_ok=True)
    log_id = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid() % 1000)
    payload = {"id": log_id, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
               "desktop": desktop, "version": 2,
               "items": [{"src": j["src"], "dst": j["dst"],
                          "size": j["size"], "mtime": j["mtime"]}
                         for j in items if j.get("completed")]}
    store.write_json(os.path.join(LOG_DIR, log_id + ".json"), payload)
    _cap_history()
    return log_id


def execute_plan(excluded=None, include_shortcuts=True, cb=None):
    """按用户勾选执行整理，全程崩溃可回滚。

    excluded 是用户取消勾选、要保留在桌面的源路径集合，为空表示全选。
    """
    if has_pending():
        return {"moved": 0, "skipped": 0,
                "error": "有一次整理没完成，请先恢复再试"}
    plan = build_plan(include_shortcuts)
    excluded_set = set(excluded or [])
    todo = []
    for group in plan["groups"]:
        for item in group["items"]:
            if item["src"] in excluded_set:
                continue
            todo.append(dict(item, category=group["category"],
                             target_dir=group["target_dir"], completed=False))
    if not todo:
        return {"moved": 0, "counts": {}, "log": "", "skipped": 0}
    managed = _load_managed()
    journal_items = []
    skipped = 0
    dirs_ok = set()
    for item in todo:
        if item["target_dir"] not in dirs_ok:
            try:
                os.makedirs(item["target_dir"], exist_ok=True)
                dirs_ok.add(item["target_dir"])
            except Exception:
                skipped += 1  # 目标目录建不了，这项跳过
                continue
        journal_items.append(item)
    # 任何物理移动之前，先把崩溃日志落盘
    journal = {"plan_id": plan["plan_id"], "desktop": plan["desktop"],
               "created": time.strftime("%Y-%m-%d %H:%M:%S"),
               "items": [{k: item[k] for k in ("src", "dst", "name",
                          "size", "mtime", "category")}
                         for item in journal_items]}
    for j in journal["items"]:
        j["completed"] = False
    store.write_json(PENDING_FILE, journal)
    moved = 0
    counts = {}
    total = max(len(journal_items), 1)
    for index, item in enumerate(journal_items):
        if cb:
            cb(100.0 * index / total, item["name"])
        if not _source_intact(item["src"], item["size"], item["mtime"]):
            skipped += 1
            continue
        try:
            shutil.move(item["src"], item["dst"])
        except Exception:
            skipped += 1
            continue
        moved += 1
        counts[item["category"]] = counts.get(item["category"], 0) + 1
        if item["target_dir"] not in managed:
            managed.append(item["target_dir"])
            _save_managed(managed)
        # 每完成一个就更新崩溃日志，保证中断点可追踪
        for j in journal["items"]:
            if j["src"] == item["src"]:
                j["completed"] = True
        store.write_json(PENDING_FILE, journal)
    log_id = ""
    if moved:
        log_id = _write_history(plan["desktop"], journal["items"])
    # 提交点：历史已落盘，再删崩溃日志
    try:
        os.remove(PENDING_FILE)
    except OSError:
        pass
    _register_existing(plan["desktop"])
    for path in _load_managed():  # 管理目录统一隐藏
        if os.path.isdir(path):
            try:
                winapi.set_hidden(path, True)
            except Exception:
                continue
    if cb:
        cb(100, "")
    return {"moved": moved, "counts": counts, "log": log_id,
            "skipped": skipped}


def recover_pending(cb=None):
    """一次整理中断后调用：把已经移走的文件移回桌面，恢复到整理前。"""
    journal = store.read_json(PENDING_FILE, None)
    if not isinstance(journal, dict):
        try:
            os.remove(PENDING_FILE)
        except OSError:
            pass
        return {"restored": 0, "error": "没有需要恢复的整理"}
    restored = 0
    items = journal.get("items", [])
    total = max(len(items), 1)
    for index, j in enumerate(reversed(items)):  # 逆序回滚
        if cb:
            cb(100.0 * index / total, j.get("name", ""))
        if not j.get("completed"):
            continue  # 没移动的不用管
        src, dst = j.get("src"), j.get("dst")
        try:
            if os.path.exists(dst) and not os.path.exists(src):
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
                restored += 1
        except Exception:
            continue
    try:
        os.remove(PENDING_FILE)
    except OSError:
        pass
    _prune_empty_dirs(journal.get("desktop") or desktop_path())
    return {"restored": restored}


def scan_desktop():
    desktop = desktop_path()
    result = {}
    total = 0
    files = 0
    try:
        entries = list(os.scandir(desktop))
    except OSError:
        return {"path": desktop, "categories": [], "files": 0, "size": 0,
                "folders": 0}
    folders = 0
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                folders += 1
                continue
            name = entry.name
            if name.lower() in SKIP_FILES or name.startswith(SKIP_PREFIX):
                continue
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        files += 1
        total += size
        cat = _category_of(os.path.splitext(name)[1])
        item = result.setdefault(cat, {"name": cat, "files": 0, "size": 0,
                                       "samples": []})
        item["files"] += 1
        item["size"] += size
        if len(item["samples"]) < 3:
            item["samples"].append(name)
    order = [name for name, _ in CATEGORIES] + [OTHER]
    categories = sorted(result.values(),
                        key=lambda c: order.index(c["name"])
                        if c["name"] in order else 99)
    return {"path": desktop, "categories": categories, "files": files,
            "size": total, "folders": folders}


def organize(include_shortcuts=True, merge_into_folder=False, cb=None):
    desktop = desktop_path()
    base = os.path.join(desktop, "青禾整理") if merge_into_folder else desktop
    moved = []
    counts = {}
    managed = _load_managed()
    if merge_into_folder and base not in managed:
        managed.append(base)
        _save_managed(managed)
    try:
        entries = list(os.scandir(desktop))
    except OSError:
        return {"moved": 0, "error": "无法读取桌面目录"}

    total = max(len(entries), 1)
    for index, entry in enumerate(entries):
        if cb:
            cb(100.0 * index / total, entry.name)
        try:
            if entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name
            if name.lower() in SKIP_FILES or name.startswith(SKIP_PREFIX):
                continue
            ext = os.path.splitext(name)[1]
            cat = _category_of(ext)
            if cat == "快捷方式" and not include_shortcuts:
                continue
            target_dir = os.path.join(base, cat)
            os.makedirs(target_dir, exist_ok=True)
            target = _unique(os.path.join(target_dir, name))
            shutil.move(entry.path, target)
            moved.append([entry.path, target])
            counts[cat] = counts.get(cat, 0) + 1
            # 只要青禾往这个文件夹移动了文件，就登记为管理文件夹。
            # 存量文件夹也能补登记，不再只认本次新建的。
            if target_dir not in managed:
                managed.append(target_dir)
                _save_managed(managed)
        except Exception:
            continue

    log_id = ""
    if moved:
        os.makedirs(LOG_DIR, exist_ok=True)
        log_id = time.strftime("%Y%m%d-%H%M%S")
        payload = {"id": log_id, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "desktop": desktop, "items": moved}
        with open(os.path.join(LOG_DIR, log_id + ".json"), "w",
                  encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=1)
    if cb:
        cb(100, "")
    # 补登记：名字恰好是青禾分类名的存量文件夹，哪怕这次没新文件移动进去
    cat_names = [n for n, _ in CATEGORIES] + [OTHER]
    for cname in cat_names:
        p = os.path.join(base, cname)
        if os.path.isdir(p) and p not in managed:
            managed.append(p)
            _save_managed(managed)
    # 清单里青禾管理的分类文件夹统一隐藏，之前漏掉或没成功的也能补上
    for path in _load_managed():
        if os.path.isdir(path):
            try:
                winapi.set_hidden(path, True)
            except Exception:
                continue
    return {"moved": len(moved), "counts": counts, "log": log_id}


def list_logs():
    if not os.path.isdir(LOG_DIR):
        return []
    out = []
    for name in sorted(os.listdir(LOG_DIR), reverse=True):
        if not name.endswith(".json"):
            continue
        path = os.path.join(LOG_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            out.append({"id": data.get("id", ""), "time": data.get("time", ""),
                        "count": len(data.get("items", [])),
                        "active": True})
        except Exception:
            continue
    return out[:10]


def restore(log_id):
    path = os.path.join(LOG_DIR, log_id + ".json")
    if not os.path.isfile(path):
        return {"restored": 0, "skipped": 0, "error": "找不到这份整理记录"}
    data = store.read_json(path, {})
    restored = 0
    skipped = 0
    for entry in reversed(data.get("items", [])):
        # 旧格式是 [src, dst] 列表，新格式是带身份的字典
        if isinstance(entry, (list, tuple)):
            src, dst = entry[0], entry[1]
            intact = True
        else:
            src, dst = entry.get("src"), entry.get("dst")
            intact = _dst_matches(dst, entry.get("size"), entry.get("mtime"))
        if not intact:
            skipped += 1
            continue
        try:
            if os.path.exists(dst) and not os.path.exists(src):
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
                restored += 1
        except Exception:
            skipped += 1
            continue
    try:
        os.remove(path)
    except OSError:
        pass
    _prune_empty_dirs(data.get("desktop") or desktop_path())
    return {"restored": restored, "skipped": skipped}


def _prune_empty_dirs(desktop):
    """还原后取消隐藏、清掉空文件夹，并更新管理清单。"""
    candidates = []
    for name, _ in CATEGORIES:
        candidates.append(os.path.join(desktop, name))
        candidates.append(os.path.join(desktop, "青禾整理", name))
    candidates.append(os.path.join(desktop, "青禾整理"))
    for path in _load_managed():  # 清单里的也纳入，避免遗漏
        if path not in candidates:
            candidates.append(path)
    for path in candidates:
        try:
            if os.path.isdir(path):
                winapi.set_hidden(path, False)
                if not os.listdir(path):
                    os.rmdir(path)
        except OSError:
            pass
    # 只保留仍然存在的，更新清单
    left = [p for p in _load_managed() if os.path.exists(p)]
    _save_managed(left)
