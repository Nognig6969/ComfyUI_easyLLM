"""easyLLM: ComfyUI node backed by a private, node-managed Strata runtime."""
from __future__ import annotations

import base64
import gc
import io
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import torch
from PIL import Image

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
STRATA_DATA = RUNTIME / "data"
STRATA_COMPONENTS = RUNTIME / "components"
STRATA_HOME = RUNTIME / "home"
STRATA_INSTALL = RUNTIME / "install"
HOST = "127.0.0.1"
LOG_DIR = ROOT / "logs"
LAUNCH_PID = LOG_DIR / "launch.pid"  # exists only while a launch is in progress
INSTALLER_URL = "https://github.com/Niko1221/Strata/releases/latest/download/install.ps1"
DEFAULT_PORT = 17690
MAX_IMAGES = 9
IMAGE_SIZES = ["480", "768", "1080", "1536", "2048"]


def _creation_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _say(text):
    try:
        print(f"[easyLLM] {text}", flush=True)
    except UnicodeError:  # some Windows consoles cannot print every character
        print(f"[easyLLM] {text}".encode("ascii", "replace").decode(), flush=True)


if os.name == "nt":
    os.system("")  # lets the Windows console show colours


def _green(text):
    return f"\033[92m{text}\033[0m"


def _runtime_env():
    env = os.environ.copy()
    # ComfyUI's Python settings must not leak into Strata's own Python.
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.update(
        PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1",
        STRATA_DATA_DIR=str(STRATA_DATA),
        STRATA_COMPONENTS_DIR=str(STRATA_COMPONENTS),
        STRATA_HOME=str(STRATA_HOME),
        STRATA_INSTALL_DIR=str(STRATA_INSTALL),
        STRATA_NO_PATH="1", STRATA_NO_PROMPT="1",
    )
    return env


def _find_strata():
    """Return the command that runs the installed Strata Terminal, or None.

    Strata's Windows package has no strata.exe: it is python\\python.exe plus strata.py.
    """
    terminal = STRATA_DATA / "terminal"
    if not terminal.is_dir():
        return None
    roots = []
    pointer = terminal / "current" / "current.txt"  # written when Windows cannot make a junction
    if pointer.is_file():
        roots.append(Path(pointer.read_text(encoding="utf-8", errors="replace").strip()))
    roots.append(terminal / "current")
    roots += sorted((p for p in terminal.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    for root in roots:
        script = root / "strata.py"
        python = root / "python" / ("python.exe" if os.name == "nt" else "bin/python3")
        if script.is_file() and python.is_file():
            return [str(python), str(script)]
    return None


def _tail(path, lines=30):
    try:
        return "\n".join(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def _ensure_strata():
    command = _find_strata()
    if command:
        return command
    if os.name != "nt":
        raise RuntimeError("easyLLM can only install Strata automatically on Windows.")
    for folder in (LOG_DIR, STRATA_DATA, STRATA_COMPONENTS, STRATA_HOME, STRATA_INSTALL):
        folder.mkdir(parents=True, exist_ok=True)
    install_log = LOG_DIR / "strata-install.log"
    ps = (
        "$ErrorActionPreference='Stop'; "
        "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; "
        f"irm -TimeoutSec 120 '{INSTALLER_URL}' | iex"
    )
    _say("Installing Strata (first run only)...")
    with install_log.open("w", encoding="utf-8", errors="replace") as log:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=_runtime_env(),
            creationflags=_creation_flags(), timeout=1800, check=False,
        )
    command = _find_strata()
    if command is None:
        raise RuntimeError(
            f"easyLLM could not install Strata (installer exit code {proc.returncode}). "
            f"See {install_log}\n{_tail(install_log, 20)}"
        )
    return command


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           creationflags=_creation_flags(), check=False)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait(timeout=30)


def _run_cli(command, args, timeout, interruptible=False):
    """Run one Strata command, echoing its progress to the ComfyUI console. Returns (exit code, output)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "strata-cli.log"
    with log_path.open("a", encoding="utf-8") as log:
        log.write("\n\n[easyLLM] strata " + " ".join(map(str, args)) + "\n")
    offset = log_path.stat().st_size
    output = []

    def drain(reader):
        for line in reader.read().splitlines():
            if line.strip():
                output.append(line)  # everything is in the log and in error messages
                if line.strip().startswith("Watch it:"):
                    _say("strata: " + line.strip())

    # Output goes to a file, not a pipe: the server Strata leaves running would hold a pipe open.
    with log_path.open("ab") as log, log_path.open("r", encoding="utf-8", errors="replace") as reader:
        reader.seek(offset)
        proc = subprocess.Popen(
            [*command, *map(str, args)], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            cwd=str(Path(command[-1]).parent), env=_runtime_env(),
            creationflags=_creation_flags(), start_new_session=os.name != "nt",
        )
        if args[0] == "launch" and "--stop" not in args:
            LAUNCH_PID.write_text(str(proc.pid), encoding="utf-8")
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if interruptible:
                    _interrupt_check()
                if time.monotonic() > deadline:
                    raise RuntimeError(f"Strata took longer than {timeout} seconds. See {log_path}")
                drain(reader)
                time.sleep(0.5)
        except BaseException:
            _kill_tree(proc)
            raise
        finally:
            if "--stop" not in args:
                LAUNCH_PID.unlink(missing_ok=True)
        drain(reader)
    return proc.returncode, "\n".join(output)


_watchdog = None


def _start_watchdog(command):
    """Make sure Strata is stopped when ComfyUI closes, including with the window's X."""
    global _watchdog
    if _watchdog is not None and _watchdog.poll() is None:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    args = [command[0], str(ROOT / "watchdog.py"), str(os.getpid()), str(LAUNCH_PID), *command]
    with (LOG_DIR / "strata-cli.log").open("ab") as log:
        options = dict(stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=_runtime_env())
        if os.name != "nt":
            _watchdog = subprocess.Popen(args, start_new_session=True, **options)
            return
        # Its own hidden console, so closing ComfyUI's window does not close it too.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            _watchdog = subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except OSError:  # this terminal does not allow breaking away
            _watchdog = subprocess.Popen(args, creationflags=flags, **options)


# Never send local requests through a system proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _health(port):
    try:
        with _OPENER.open(f"http://{HOST}:{int(port)}/health", timeout=3) as response:
            return json.loads(response.read().decode("utf-8")).get("service") == "strata"
    except Exception:
        return False


def _stream_chat(url, payload, timeout, cancel):
    body = dict(payload, stream=True)
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    content, reasoning = [], []
    tokens, speed, first = 0, 0.0, None
    with _OPENER.open(req, timeout=timeout) as response:
        # Leaving this block closes the connection, which makes Strata stop generating.
        while not cancel.is_set():
            line = response.readline()
            if not line:
                break
            line = line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                packet = json.loads(data)
            except json.JSONDecodeError:
                continue
            if packet.get("error"):
                raise RuntimeError(f"Strata reported an error: {packet['error']}")
            tokens = (packet.get("usage") or {}).get("completion_tokens") or tokens
            speed = (packet.get("timings") or {}).get("predicted_per_second") or speed
            for choice in packet.get("choices") or []:
                delta = choice.get("delta") or {}
                if first is None and (delta.get("content") or delta.get("reasoning_content")):
                    first = time.perf_counter()
                content.append(delta.get("content") or "")
                reasoning.append(delta.get("reasoning_content") or "")
    if not speed and tokens and first is not None:  # Strata sent no speed: work it out
        speed = tokens / max(time.perf_counter() - first, 1e-6)
    return "".join(content), "".join(reasoning), speed


def _interrupt_check():
    try:
        import comfy.model_management as mm
    except ImportError:
        return
    mm.throw_exception_if_processing_interrupted()


def _stream_interruptible(url, payload, timeout):
    result, done, cancel = {}, threading.Event(), threading.Event()

    def worker():
        try:
            result["value"] = _stream_chat(url, payload, timeout, cancel)
        except BaseException as exc:
            result["error"] = exc
        finally:
            done.set()

    threading.Thread(target=worker, daemon=True).start()
    try:
        while not done.wait(0.5):
            _interrupt_check()
    except BaseException:
        cancel.set()
        done.wait(5)
        raise
    if "error" in result:
        raise result["error"]
    return result["value"]


def _free_comfyui_vram():
    try:
        import comfy.model_management as mm
        mm.unload_all_models()
        gc.collect()
        mm.soft_empty_cache()
        print("[easyLLM] Unloaded ComfyUI models to make room for Strata.")
    except Exception as exc:
        print(f"[easyLLM] Could not unload ComfyUI models: {exc}")


def _image_to_data_url(tensor: torch.Tensor, max_size: int):
    arr = tensor.detach().float().cpu().numpy()
    if arr.ndim == 4:
        arr = arr[0]
    arr = np.clip(arr * 255.0, 0, 255).astype(np.uint8)
    image = Image.fromarray(arr)
    image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=90, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _validate_model_folder(folder_text):
    raw = str(folder_text or "").strip().strip('"')
    if not raw:
        raise ValueError("Enter the full path to the folder containing your GGUF model and mmproj files.")
    folder = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
    if not folder.is_dir():
        raise FileNotFoundError(f"Model folder does not exist: {folder}")
    ggufs = [p for p in folder.glob("*.gguf") if p.is_file()]
    models = [p for p in ggufs if "mmproj" not in p.name.lower()]
    mmprojs = [p for p in ggufs if "mmproj" in p.name.lower()]
    if not models:
        raise FileNotFoundError(f"No model GGUF files were found in: {folder}")
    # Strata scans the folder by GGUF contents and recognises model shards, picture
    # readers, PLE tables and draft files. Avoid guessing roles from filenames here.
    return folder, mmprojs


class _StrataManager:
    """Keeps track of the one Strata server this node started. It stays up until an unload run."""

    def __init__(self):
        self.lock = threading.RLock()
        self.running_key = None

    def start(self, folder, context, port, timeout):
        with self.lock:
            key = (str(folder), int(context), int(port))
            if self.running_key == key and _health(port):
                return True
            command = _ensure_strata()
            _start_watchdog(command)
            if self.running_key is not None and self.running_key != key:
                self.stop()  # different model or settings: free the old one first
            self.running_key = None
            # --restart: Strata keeps a server that already matches (for example one left
            # from before a ComfyUI restart) and replaces one that does not.
            args = [
                "launch", "--model-path", str(folder), "--context", int(context),
                "--vision", "on", "--access", "local", "--port", int(port),
                "--no-api-key", "--restart", "--yes", "--no-tui",
            ]
            try:
                code, output = _run_cli(command, args, int(timeout), interruptible=True)
            except BaseException:
                try:
                    self.stop()  # cancelled or timed out: do not leave a half-loaded server
                except Exception as exc:
                    _say(f"Could not stop Strata: {exc}")
                raise
            if code != 0:
                tail = "\n".join(output.splitlines()[-15:])
                raise RuntimeError(f"Strata could not start the model (exit code {code}).\n{tail}")
            for _ in range(30):
                if _health(port):
                    self.running_key = key
                    return False
                _interrupt_check()
                time.sleep(1)
            raise RuntimeError(f"Strata reported success but nothing is answering on {HOST}:{port}.")

    def stop(self):
        with self.lock:
            key, self.running_key = self.running_key, None
            command = _find_strata()
            if command is None:
                return
            code, output = _run_cli(command, ["launch", "--stop"], 300)
            if code != 0 or (key and _health(key[2])):
                raise RuntimeError(f"Strata did not stop, so the model may still be in memory.\n{output}")
            _say("Server stopped and model unloaded.")


_MANAGER = _StrataManager()


class EasyLLMNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model_folder": ("STRING", {"default": "", "multiline": False, "placeholder": "Full path to folder containing model GGUF + mmproj"}),
                "system_prompt": ("STRING", {"default": "You are a helpful assistant. Follow the user's instructions precisely.", "multiline": True}),
                "user_prompt": ("STRING", {"default": "Look at the supplied image(s) and describe what you see.", "multiline": True}),
                "context_size": ("INT", {"default": 12288, "min": 4096, "max": 524288, "step": 1024}),
                "max_output_tokens": ("INT", {"default": 8192, "min": 1, "max": 131072, "step": 1}),
                "temperature": ("FLOAT", {"default": 0.7, "min": 0.0, "max": 2.0, "step": 0.01}),
                "top_p": ("FLOAT", {"default": 0.8, "min": 0.0, "max": 1.0, "step": 0.01}),
                "reasoning": ("BOOLEAN", {"default": False}),
                "unload_after_run": ("BOOLEAN", {"default": True}),
                "server_port": ("INT", {"default": DEFAULT_PORT, "min": 1024, "max": 65535}),
                "startup_timeout": ("INT", {"default": 300, "min": 60, "max": 86400}),
            },
            "optional": {
                **{f"image_{i}": ("IMAGE",) for i in range(1, MAX_IMAGES + 1)},
                "frequency_penalty": ("FLOAT", {"default": 0.0, "min": -2.0, "max": 2.0, "step": 0.01}),
                "presence_penalty": ("FLOAT", {"default": 0.0, "min": -2.0, "max": 2.0, "step": 0.01}),
                "free_comfyui_vram": ("BOOLEAN", {"default": True}),
                "max_image_size": (IMAGE_SIZES, {"default": "1080"}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 2147483647}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("response", "reasoning")
    FUNCTION = "run_llm"
    CATEGORY = "LLM/easyLLM"
    OUTPUT_NODE = True  # run on Queue even when the outputs are not connected

    def run_llm(self, model_folder, system_prompt, user_prompt, context_size, max_output_tokens,
                temperature, top_p, reasoning, unload_after_run, server_port, startup_timeout,
                frequency_penalty=0.0, presence_penalty=0.0, free_comfyui_vram=True,
                max_image_size="1080", seed=0, **kwargs):
        folder, mmprojs = _validate_model_folder(model_folder)
        images = [(i, kwargs.get(f"image_{i}")) for i in range(1, MAX_IMAGES + 1)]
        images = [(i, img) for i, img in images if img is not None]
        if images and not mmprojs:
            _say("No mmproj GGUF was found beside the model. Strata may download it.")

        content = [{"type": "text", "text": user_prompt}] if user_prompt.strip() else []
        for index, image in images:
            content.append({"type": "text", "text": f"Image {index}:"})
            content.append({"type": "image_url", "image_url": {"url": _image_to_data_url(image, int(max_image_size))}})
        if not content:
            raise ValueError("Enter a user prompt or connect an image.")
        messages = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": content})
        payload = {
            "messages": messages,
            "max_tokens": int(max_output_tokens),
            "temperature": float(temperature),
            "top_p": float(top_p),
            "frequency_penalty": float(frequency_penalty),
            "presence_penalty": float(presence_penalty),
            "reasoning_effort": "high" if reasoning else "none",
            "seed": int(seed),
        }

        if free_comfyui_vram:
            _free_comfyui_vram()
        succeeded = False
        try:
            started = time.perf_counter()
            reused = _MANAGER.start(folder, context_size, server_port, startup_timeout)
            note = " (already loaded)" if reused else ""
            _say(f"Server started in {_green(f'{time.perf_counter() - started:.1f}s')}{note}")
            started = time.perf_counter()
            try:
                response, thought, speed = _stream_interruptible(
                    f"http://{HOST}:{int(server_port)}/v1/chat/completions", payload,
                    max(600, int(startup_timeout)),
                )
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Strata API error {exc.code}: {detail}") from exc
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Could not connect to Strata on port {server_port}: {exc.reason}") from exc
            if not response.strip():
                hint = " The reply was all reasoning; raise max_output_tokens." if thought.strip() else ""
                raise RuntimeError("Strata returned an empty response." + hint)
            rate = _green(f"{speed:.1f} tok/s") if speed else "tok/s not reported"
            _say(f"{rate} | LLM finished in {_green(f'{time.perf_counter() - started:.1f}s')}")
            succeeded = True
        finally:
            # Unload also after an error or a cancel, when the user asked for it.
            if unload_after_run:
                try:
                    _MANAGER.stop()
                except Exception as exc:
                    if succeeded:
                        raise
                    _say(f"Could not stop Strata: {exc}")  # keep the original error
        return response.strip(), thought.strip()


class _AnyType(str):
    """Lets an input or output connect to any type."""

    def __ne__(self, other):
        return False


ANY = _AnyType("*")


class EasyLLMUnloadAll:
    """Stops Strata and frees ComfyUI's models and cached results."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {}, "optional": {"anything": (ANY,)}}

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")  # never skipped as cached

    RETURN_TYPES = (ANY,)
    RETURN_NAMES = ("anything",)
    FUNCTION = "unload"
    CATEGORY = "LLM/easyLLM"
    OUTPUT_NODE = True

    def unload(self, anything=None):
        try:
            _MANAGER.stop()
        finally:
            _free_comfyui_memory()
        return (anything,)


def _free_comfyui_memory():
    import comfy.model_management as mm
    from server import PromptServer

    mm.unload_all_models()
    # The same switches as ComfyUI's own "free memory": applied when this workflow finishes,
    # which also drops cached node results.
    queue = PromptServer.instance.prompt_queue
    queue.set_flag("unload_models", True)
    queue.set_flag("free_memory", True)
    gc.collect()
    mm.soft_empty_cache()
    _say("Unloaded ComfyUI models; cached results are cleared when the workflow ends.")


class EasyLLMPassthrough:
    """Stands in for a bypassed easyLLM node (swapped in by web/js/bypass_passthrough.js)."""

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING", {"default": "", "multiline": True})}}

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("response", "reasoning")
    FUNCTION = "passthrough"
    CATEGORY = "LLM/easyLLM"

    def passthrough(self, text):
        return text, ""


NODE_CLASS_MAPPINGS = {"EasyLLMNode": EasyLLMNode, "EasyLLMUnloadAll": EasyLLMUnloadAll,
                       "EasyLLMPassthrough": EasyLLMPassthrough}
NODE_DISPLAY_NAME_MAPPINGS = {"EasyLLMNode": "easyLLM", "EasyLLMUnloadAll": "easyLLM Unload All",
                              "EasyLLMPassthrough": "easyLLM Passthrough (internal)"}
