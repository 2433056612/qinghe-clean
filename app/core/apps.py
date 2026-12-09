# -*- coding: utf-8 -*-
"""已安装软件清单与卸载（作者：李青禾）"""
import os
import subprocess
import winreg

from core import force

ROOTS = [
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
     winreg.KEY_WOW64_64KEY),
    (winreg.HKEY_LOCAL_MACHINE,
     r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
     winreg.KEY_WOW64_64KEY),
    (winreg.HKEY_CURRENT_USER,
     r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", 0),
]

SKIP_RELEASE = {"update", "hotfix", "security update", "servicepack"}
CREATE_NO_WINDOW = 0x08000000


def _read(key, name, default=None):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


def _fmt_date(raw):
    text = str(raw or "").strip()
    if len(text) == 8 and text.isdigit():
        return "%s-%s-%s" % (text[:4], text[4:6], text[6:])
    return text


def list_apps():
    apps = []
    seen = set()
    for hive, path, extra in ROOTS:
        try:
            root = winreg.OpenKey(hive, path, 0, winreg.KEY_READ | extra)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(root)[0]
        except OSError:
            continue
        for index in range(count):
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                continue
            try:
                key = winreg.OpenKey(root, sub)
            except OSError:
                continue
            try:
                name = _read(key, "DisplayName")
                if not name or not name.strip():
                    continue
                if _read(key, "SystemComponent", 0) == 1:
                    continue
                if _read(key, "NoDisplay", 0) == 1:
                    continue
                if _read(key, "ParentKeyName"):
                    continue
                release = str(_read(key, "ReleaseType", "") or "").lower()
                if release.replace(" ", " ") in SKIP_RELEASE:
                    continue
                uid = "%s|%s" % (sub, name)
                if uid in seen:
                    continue
                seen.add(uid)

                uninstall = str(_read(key, "UninstallString", "") or "").strip()
                quiet = str(_read(key, "QuietUninstallString", "") or "").strip()
                location = str(_read(key, "InstallLocation", "") or "").strip().strip('"')
                size = _read(key, "EstimatedSize", 0) or 0
                apps.append({
                    "key": sub,
                    "name": name.strip(),
                    "version": str(_read(key, "DisplayVersion", "") or "").strip(),
                    "publisher": str(_read(key, "Publisher", "") or "").strip(),
                    "location": location,
                    "uninstall": uninstall,
                    "quiet": quiet or uninstall,
                    "size": int(size) * 1024,
                    "date": _fmt_date(_read(key, "InstallDate", "")),
                    "machine": hive == winreg.HKEY_LOCAL_MACHINE and "本机" or "当前用户",
                })
            finally:
                try:
                    winreg.CloseKey(key)
                except OSError:
                    pass
    apps.sort(key=lambda item: item["name"].lower())
    return apps


def _run(command):
    """执行卸载命令，返回是否已经拉起来。"""
    command = command.strip()
    if not command:
        return False, ""
    # MsiExec 的静默卸载
    if "msiexec" in command.lower():
        lower = command.lower()
        if "/x" in lower and "/qn" not in lower:
            command = command + " /qn /norestart"
    try:
        subprocess.Popen(["cmd", "/c", command], cwd=os.environ.get("TEMP", "."),
                         creationflags=CREATE_NO_WINDOW, close_fds=True)
        return True, command
    except Exception as exc:
        return False, str(exc)


def uninstall(app, quiet=False):
    """普通卸载：调用软件自己的卸载程序。"""
    command = (app.get("quiet") if quiet else app.get("uninstall")) or app.get("uninstall")
    ok, detail = _run(command or "")
    return {"ok": ok, "command": detail,
            "error": None if ok else "这个软件没有登记卸载命令，可以用强力删除移除它的目录"}


def strong_uninstall(app):
    """强力卸载：先结束占用进程，再调卸载程序，最后报告残留。"""
    location = app.get("location") or ""
    killed = []
    if location and os.path.isdir(location):
        killed = force.unlock(location, deep=False)
    ok, detail = _run(app.get("quiet") or app.get("uninstall") or "")
    return {"ok": ok, "command": detail, "killed": killed,
            "location": location,
            "error": None if ok else "没有可用的卸载命令，请改用「强力删除」"}


def forget(name):
    """把已经删掉目录的软件从「应用」列表里去掉，避免留下打不开的条目。"""
    name = (name or "").strip()
    if not name:
        return 0
    removed = 0
    for hive, path, extra in ROOTS:
        try:
            root = winreg.OpenKey(hive, path, 0, winreg.KEY_READ | extra)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(root)[0]
        except OSError:
            continue
        for index in range(count):
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                continue
            try:
                key = winreg.OpenKey(root, sub)
            except OSError:
                continue
            display = str(_read(key, "DisplayName", "") or "").strip()
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
            if display != name:
                continue
            try:
                full = winreg.OpenKey(hive, path + "\\" + sub, 0,
                                      winreg.KEY_ALL_ACCESS | extra)
                winreg.CloseKey(full)
                winreg.DeleteKey(hive, path + "\\" + sub)
                removed += 1
            except OSError:
                continue
    return removed


def leftover_size(app):
    location = app.get("location") or ""
    if location and os.path.isdir(location):
        size, files = force.measure(location)
        return {"size": size, "files": files, "path": location}
    return {"size": 0, "files": 0, "path": location}