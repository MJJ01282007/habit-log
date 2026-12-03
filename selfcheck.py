# -*- coding: utf-8 -*-
"""启动前的自检：端口在听就不动；端口空着但有残留 python app.py 就清掉。
最后打印手机能用的地址。"""
import socket
import subprocess
import sys

PORT = 8000


def pids_on_port(port):
    out = []
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                           capture_output=True, text=True, errors="ignore",
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            p = line.split()
            if len(p) >= 5 and p[3] == "LISTENING" and p[1].endswith(":" + str(port)):
                if p[4].isdigit():
                    out.append(int(p[4]))
    except Exception:
        pass
    return sorted(set(out))


def app_pids():
    out = []
    try:
        cmd = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
               "Where-Object { $_.CommandLine -like '*app.py*' } | "
               "ForEach-Object { $_.ProcessId }")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, errors="ignore",
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            if line.strip().isdigit():
                out.append(int(line.strip()))
    except Exception:
        pass
    return sorted(set(out))


def kill(pid):
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, creationflags=0x08000000)
    except Exception:
        pass


def lan_ips():
    ips = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return sorted(set(ips))


def main():
    listening = pids_on_port(PORT)
    running = app_pids()

    if not listening and running:
        print("cleaning %d stale process(es)..." % len(running))
        for p in running:
            kill(p)

    if listening:
        print("already running on port %d" % PORT)
    else:
        print("not running on port %d" % PORT)
        print("run start_service.cmd to launch it")

    ips = lan_ips()
    if ips:
        print("")
        print("phone (same wifi):")
        for i in ips:
            print("  http://%s:%d" % (i, PORT))
    else:
        print("no lan ip found")


if __name__ == "__main__":
    main()
