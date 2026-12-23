# easyLLM — ComfyUI custom node

A ComfyUI node that manages its own private [Strata](https://github.com/Niko1221/Strata) runtime and sends text and image prompts to a local Strata server.

## What it does

- One **Model folder** input: paste the full path to the folder containing the model `.gguf` file(s) and its matching `mmproj` file.
- Starts Strata automatically the first time the node runs. The Strata Terminal and engine components are installed under this custom-node folder, not into ComfyUI's Python environment and not onto the system PATH.
- Uses Strata's `--model-path` folder support and enables vision. Strata detects the picture-reader `mmproj` in the model folder.
- Supports text and up to 9 dynamically revealed image inputs.
- Returns the response and any streamed reasoning as separate `STRING` outputs.
- Keeps the server and model loaded between runs, or stops the server after a run if `unload_after_run` is on.
- Can unload ComfyUI models before starting Strata to make room in VRAM.

The model files are **not copied**. Keep them wherever they already live and paste that directory into the node.

![easyLLM](Node.jpg)

## Install

Clone or extract this folder into `ComfyUI/custom_nodes/ComfyUI_easyLLM/`, then restart ComfyUI. On the first node execution, easyLLM installs the official Strata Terminal and its engine components into `ComfyUI/custom_nodes/ComfyUI_easyLLM/runtime/`. This requires an internet connection. Installation is hidden (no extra PowerShell window) and does not change the user's PATH.

The `runtime/` and `logs/` folders are git-ignored. A later `git pull` updates the node without including or overwriting the installed Strata runtime. A fresh clone installs its own runtime the first time it is used.

## Model folder

Paste the folder path, for example:

`T:\AI\AI Models\LLM\Qwen4-35B-A3B-UD-IQ4_XS`

Strata only runs the model families listed in its [README](https://github.com/Niko1221/Strata#models). Other GGUF models will not load.

The folder should contain the model GGUF (or all shards of a split GGUF model) and the matching `mmproj*.gguf` file. Do not put multiple unrelated main models in the same folder; keep each model and its picture reader together in its own directory. Strata may also acquire model-specific supporting components on first launch.

## Node controls

| Input | Purpose |
| --- | --- |
| `model_folder` | Full path to the model folder containing the model and picture-reader files. |
| `system_prompt`, `user_prompt` | Prompts sent to the model. |
| `context_size` | Context window in tokens; defaults to 131072 (128K). |
| `max_output_tokens` | Maximum generated tokens. |
| `temperature`, `top_p` | Standard sampling controls. |
| `reasoning` | Allows model reasoning when enabled; otherwise requests thinking off where supported. |
| `image_1` … `image_9` | Optional image inputs; the next slot appears when the previous last slot is connected. |
| `max_image_size` | Maximum image dimension before encoding to JPEG. |
| `free_comfyui_vram` | Unloads ComfyUI models before the Strata run. |
| `unload_after_run` | Off (default): the server and model stay loaded and the next run reuses them. On: the server stops after the run and the model is unloaded. |
| `server_port` | Private local server port (default `17690`). |
| `startup_timeout` | Longest time Strata may take to start, including first-run downloads (default 7200 seconds). |
| `seed` | Change it (or set it to randomize) to generate again with the same prompt. |

The node uses `127.0.0.1` only and disables API-key authentication for this local-only server. It does not expose the server to the LAN.

## easyLLM Unload All

Stops Strata, unloads ComfyUI's models and clears cached results. Connect the last output of your workflow (for example the LLM `response` or a saved image) to its `anything` input so it runs after that step.

## Logs and troubleshooting

- `logs/strata-install.log` — first-run Strata installation output.
- `logs/strata-cli.log` — Strata launch and stop output (also shown in the ComfyUI console).

Closing ComfyUI (including with the window's X) stops the server and unloads the model. Turning it on also stops any other server you started with `strata launch`.

If the server cannot start, inspect the latest lines in `strata-cli.log`. Confirm that the model folder contains one model (including all shards, if split) and the matching `mmproj` file. Strata's own compatibility checks may download supporting files on first launch.

## Runtime separation

The Strata Terminal, engine components, settings, and model-run configuration are directed to this node's `runtime/` directory. The GGUF model files remain in the user-selected folder. Nothing is installed into ComfyUI's Python environment.
