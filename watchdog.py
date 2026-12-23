"""Stops Strata once ComfyUI has gone, however it was closed.

Runs as its own hidden process: watchdog.py <ComfyUI pid> <launch pid file> <strata command...>
"""
import os
import signal
import subprocess
import sys
import time


def wait_for_exit(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if handle:
            kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
    else:
        while os.getppid() == pid:
            time.sleep(1)


def kill_unfinished_launch(pid_file):
    """If ComfyUI closed while a model was still loading, end that launch first."""
    try:
        with open(pid_file, encoding="utf-8") as f:
            pid = int(f.read())
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.killpg(pid, signal.SIGKILL)
        os.remove(pid_file)
    except (OSError, ValueError):
        pass  # no launch in progress


if __name__ == "__main__":
    wait_for_exit(int(sys.argv[1]))
    kill_unfinished_launch(sys.argv[2])
    subprocess.run([*sys.argv[3:], "launch", "--stop"], stdin=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=300)
