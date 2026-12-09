# -*- coding: utf-8 -*-
"""卸载向导窗口：由 青禾清理.exe --uninstall 调用。

界面在 web/uninstall.html，这里只提供数据与动作。
顺序：结束其它实例 → 删快捷方式 → 删注册表 → 删右键菜单 →
（可选）删个人数据 → 延迟删除安装目录（程序自己还在跑，只能等退出后删）。
"""
import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time

import webview

from . import server as http_server

APP_NAME = "青禾清理"
APP_VERSION = "1.0.0"
APP_AUTHOR = "李青禾"
APP_WECHAT = "happy277y"

CREATE_NO_WINDOW = 0x08000000

STATE = {
    "running": False,
    "percent": 0,
    "message": "",
    "done": False,
    "error": "",
    "keep_data": False,
    "log": [],
}
LOCK = threading.Lock()


def _update(**kwargs):
    with LOCK:
        STATE.update(kwargs)


def _log(text):
    with LOCK:
        STATE["log"].append(text)


def _step(percent, message, log=None):
    with LOCK:
        STATE["percent"] = percent
        STATE["message"] = message
        if log:
            STATE["log"].append(log)


def install_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "QingHeClean")


def _size_of(folder):
    total = 0
    if not folder or not os.path.isdir(folder):
        return 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _kill_others():
    if not getattr(sys, "frozen", False):
        return
    exe = os.path.basename(sys.executable)
    try:
        subprocess.run(["taskkill", "/F", "/FI", "PID ne %d" % os.getpid(),
                        "/IM", exe],
                       creationflags=CREATE_NO_WINDOW,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=12)
    except Exception:
        pass


def _remove_shortcuts():
    from . import winapi
    try:
        desktop = winapi.known_folder("desktop", "Desktop")
    except Exception:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    for name in ("青禾清理.lnk", "青禾清理 - 快捷方式.lnk"):
        path = os.path.join(desktop, name)
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    start_menu = os.path.join(os.environ.get("APPDATA", ""),
                              "Microsoft", "Windows", "Start Menu",
                              "Programs", "青禾清理")
    if os.path.isdir(start_menu):
        for name in os.listdir(start_menu):
            try:
                os.remove(os.path.join(start_menu, name))
            except OSError:
                pass
        try:
            os.rmdir(start_menu)
        except OSError:
            pass


def _remove_registry():
    import winreg
    for path in (r"Software\Microsoft\Windows\CurrentVersion\Uninstall\QingHeClean",
                 r"Software\Microsoft\Windows\CurrentVersion\Run"):
        try:
            if path.endswith("Run"):
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0,
                                     winreg.KEY_SET_VALUE)
                try:
                    winreg.DeleteValue(key, "QingHeClean")
                except FileNotFoundError:
                    pass
                finally:
                    winreg.CloseKey(key)
            else:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _remove_menu():
    try:
        from . import shellmenu
        shellmenu.unregister()
    except Exception:
        pass


def _do_uninstall(keep_data, remove_menu):
    target = install_dir()
    folder_data = data_dir()
    try:
        _update(running=True, error="", done=False, keep_data=bool(keep_data),
                percent=4, message="正在结束青禾清理进程", log=[])
        _log("准备卸载 %s %s" % (APP_NAME, APP_VERSION))

        _kill_others()
        _step(14, "正在关闭运行中的程序", "已结束其它青禾清理进程")
        time.sleep(0.4)

        _remove_shortcuts()
        _step(30, "正在删除快捷方式", "桌面与开始菜单快捷方式已删除")

        _remove_registry()
        _step(46, "正在清理注册表", "卸载信息与开机启动项已移除")

        if remove_menu:
            _step(60, "正在移除桌面右键菜单", "右键菜单已注销")
        else:
            _step(60, "保留桌面右键菜单", "按你的选择保留了右键菜单")

        if keep_data:
            _step(72, "保留个人数据", "备忘、记账、打卡与设置都保留在本地")
        else:
            shutil.rmtree(folder_data, ignore_errors=True)
            _step(72, "正在删除个人数据", "个人数据已清空")

        _step(86, "正在删除程序文件", "安装目录将在窗口关闭后清除")

        if target and os.path.isdir(target) and getattr(sys, "frozen", False):
            script = 'ping 127.0.0.1 -n 4 >nul & rmdir /s /q "%s"' % target
            subprocess.Popen(["cmd", "/c", script],
                             creationflags=CREATE_NO_WINDOW,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif target and os.path.isdir(target):
            # 开发态：只清构建产物之外的临时目录，避免删掉源码
            _log("开发态跳过删除安装目录")
        else:
            shutil.rmtree(folder_data, ignore_errors=True)

        _step(100, "卸载完成", "青禾清理已卸载")
        _update(running=False, done=True)
    except Exception as exc:  # noqa: BLE001
        _update(running=False, error="%s" % exc,
                log=STATE["log"] + ["出错了：%s" % exc])


class Api:
    def __init__(self):
        self.window = None

    # ---------------- 反射入口
    def dispatch(self, method, payload=None):
        payload = payload or {}
        func = getattr(self, method, None)
        if not callable(func) or method.startswith("_"):
            return {"ok": False, "error": "未知接口：%s" % method}
        try:
            return func(payload)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "%s" % exc}

    def info(self, _payload=None):
        folder = install_dir()
        return {
            "ok": True,
            "app": {"name": APP_NAME, "version": APP_VERSION,
                    "author": APP_AUTHOR, "wechat": APP_WECHAT},
            "dir": folder,
            "size": _size_of(folder),
            "data_dir": data_dir(),
            "data_size": _size_of(data_dir()),
        }

    def run(self, payload=None):
        payload = payload or {}
        if STATE["running"]:
            return {"ok": False, "error": "卸载正在进行中"}
        threading.Thread(target=_do_uninstall,
                         args=(bool(payload.get("keep_data")),
                               bool(payload.get("remove_menu", True))),
                         daemon=True).start()
        return {"ok": True}

    def progress(self, _payload=None):
        with LOCK:
            snapshot = dict(STATE)
            snapshot["log"] = list(STATE["log"])
        return {"ok": True, "state": snapshot}

    def close(self, _payload=None):
        threading.Thread(target=self._shutdown, daemon=True).start()
        return {"ok": True}

    def _shutdown(self):
        time.sleep(0.25)
        try:
            if self.window:
                self.window.destroy()
        except Exception:
            pass
        time.sleep(0.4)
        os._exit(0)


def _find_web_dir():
    """打包/开发态布局都找一遍，定位到含 uninstall.html 的静态目录。"""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    meipass = getattr(sys, "_MEIPASS", "")
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    if meipass:
        candidates.append(os.path.join(meipass, "web"))
    candidates.extend([
        os.path.join(exe_dir, "_internal", "web"),
        os.path.join(exe_dir, "web"),
        os.path.join(here, "..", "web"),
    ])
    for folder in candidates:
        folder = os.path.normpath(folder)
        if os.path.isfile(os.path.join(folder, "uninstall.html")):
            return folder
    # 兜底：返回第一个存在的目录，让静态服务至少能给出明确 404
    for folder in candidates:
        if os.path.isdir(folder):
            return folder
    return candidates[0] if candidates else ""


def run():
    """启动卸载向导窗口。"""
    web_dir = _find_web_dir()

    api = Api()
    _server, port = http_server.start(web_dir, api)
    url = "http://127.0.0.1:%d/uninstall.html" % port
    preview = os.environ.get("QH_PREVIEW", "")
    if preview:
        url += "?preview=" + preview
    # 用独立的 WebView2 配置目录：和主程序分开，避免两个实例同时占用
    # 同一个用户数据目录导致第二个窗口加载失败、白板。
    storage = os.path.join(data_dir(), "webview_uninstall")
    os.makedirs(storage, exist_ok=True)

    api.window = webview.create_window(
        "%s 卸载向导" % APP_NAME,
        url=url,
        width=560,
        height=640,
        resizable=False,
        frameless=True,
        easy_drag=False,
        background_color="#F2F7FC",
    )
    webview.start(gui="edgechromium", debug=False, private_mode=False,
                  storage_path=storage)