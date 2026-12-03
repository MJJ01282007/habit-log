# -*- coding: utf-8 -*-
"""habit-log 服务控制面板 —— 只管启动/停止/自检，不展示任何数据。"""
import os
import re
import socket
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox

BASE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(BASE, "app.py")
PORT = 8000
BG = "#0e1015"
CARD = "#1a1d26"
TX = "#e6e8ef"
TX2 = "#8b90a0"
AC = "#2f5bff"
OK = "#22a06b"
BAD = "#d13438"


def pids_on_port(port):
    """找出占用某端口的 PID 列表（Windows netstat）。"""
    out = []
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                           capture_output=True, text=True, errors='ignore',
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            p = line.split()
            if len(p) >= 5 and p[3] == "LISTENING" and p[1].endswith(":" + str(port)):
                if p[4].isdigit():
                    out.append(int(p[4]))
    except Exception:
        pass
    return sorted(set(out))


def python_pids():
    """所有跑着 app.py 的 python 进程（PowerShell 查，wmic 新版已弃用）。"""
    out = []
    try:
        cmd = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
               "Where-Object { $_.CommandLine -like '*app.py*' } | "
               "ForEach-Object { $_.ProcessId }")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, errors='ignore',
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                out.append(int(line))
    except Exception:
        pass
    return sorted(set(out))


def kill(pid):
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, creationflags=0x08000000)
        return True
    except Exception:
        return False


def lan_ips():
    ips = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    if not ips:
        try:
            r = subprocess.run(["ipconfig"], capture_output=True, text=True, errors='ignore',
                               creationflags=0x08000000)
            ips = re.findall(r"IPv4[^\d]*(\d+\.\d+\.\d+\.\d+)", r.stdout or "")
            ips = [x for x in ips if not x.startswith("127.")]
        except Exception:
            pass
    return sorted(set(ips))


class Panel(object):
    def __init__(self):
        self.win = tk.Tk()
        self.win.title("habit-log")
        self.win.configure(bg=BG)
        self.win.geometry("420x300")
        self.win.resizable(False, False)
        self.proc = None
        self.build()

    def label(self, text, size=12, color=TX, bold=False, pady=(0, 0)):
        f = ("Microsoft YaHei UI", size, "bold" if bold else "normal")
        lb = tk.Label(self.win, text=text, bg=BG, fg=color, font=f,
                      justify="left", anchor="w", wraplength=380)
        lb.pack(fill="x", padx=22, pady=pady)
        return lb

    def build(self):
        self.label("habit-log 服务", 20, TX, True, (22, 4))
        self.st = self.label("检查中…", 12, TX2)
        self.addr = self.label("", 12, TX2)
        self.warn = self.label("", 11, BAD, False, (4, 0))

        row = tk.Frame(self.win, bg=BG)
        row.pack(fill="x", padx=22, pady=(18, 0))

        def btn(text, cmd, color=AC):
            b = tk.Button(row, text=text, command=cmd, bg=color, fg="#fff",
                          font=("Microsoft YaHei UI", 11, "bold"),
                          relief="flat", bd=0, activebackground=color,
                          activeforeground="#fff", cursor="hand2",
                          width=7, pady=8)
            b.pack(side="left", padx=(0, 8))
            return b

        btn("启动", self.start)
        btn("停止", self.stop, "#2a2d3a")
        btn("重启", self.restart, "#2a2d3a")
        btn("自检", self.check, "#2a2d3a")

        self.log = tk.Label(self.win, text="", bg=BG, fg=TX2,
                            font=("Consolas", 9), justify="left", anchor="w")
        self.log.pack(fill="x", padx=22, pady=(14, 0))

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.after(300, self.check)

    def tail(self, text):
        self.log.config(text=text[-300:])

    def check(self):
        """自检：端口有没有在听；端口空但有残留进程才清掉。"""
        msgs = []
        pids = pids_on_port(PORT)
        app_p = python_pids()

        if not pids and app_p:
            msgs.append("端口空着但有 %d 个残留进程，清掉" % len(app_p))
            for p in app_p:
                kill(p)
            app_p = []

        if pids and not app_p:
            msgs.append("端口 %d 被别的程序占着（PID %s）" % (PORT, ",".join(map(str, pids))))

        alive = bool(pids)
        if alive:
            self.st.config(text="\u25cf \u6b63\u5728\u8fd0\u884c", fg=OK)
            ips = lan_ips()
            self.addr.config(text="\n".join("http://%s:%d" % (i, PORT) for i in ips)
                             or "\u62ff\u4e0d\u5230\u5c40\u57df\u7f51\u5730\u5740")
            self.warn.config(text="")
        else:
            self.st.config(text="\u25cf \u6ca1\u6709\u8fd0\u884c", fg=BAD)
            self.addr.config(text="\u70b9\u300c\u542f\u52a8\u300d")
            self.warn.config(text="\uff1b".join(msgs) if msgs else "")

        self.tail("\n".join(msgs) if msgs else "\u81ea\u68c0\u901a\u8fc7")
        return alive

    def start(self):
        if pids_on_port(PORT):
            self.check()
            if pids_on_port(PORT):
                messagebox.showwarning("habit-log", "端口 %d 还被占着，先点「停止」或关掉占用的程序。" % PORT)
                return
        flags = 0x08000000 | 0x00000008  # NO_WINDOW | DETACHED
        try:
            self.proc = subprocess.Popen(
                [sys.executable or "python", "app.py"],
                cwd=BASE, creationflags=flags,
                stdout=open(os.path.join(BASE, "run.log"), "a"),
                stderr=subprocess.STDOUT)
        except Exception as e:
            messagebox.showerror("watch", "起不来：" + str(e))
            return
        self.win.after(1200, self.check)

    def stop(self):
        n = 0
        for p in python_pids():
            if kill(p):
                n += 1
        for p in pids_on_port(PORT):
            if kill(p):
                n += 1
        self.tail("停了 %d 个进程" % n if n else "本来就没在跑")
        self.check()

    def restart(self):
        self.stop()
        self.win.after(600, self.start)

    def close(self):
        self.win.destroy()

    def run(self):
        self.win.mainloop()


if __name__ == "__main__":
    Panel().run()
