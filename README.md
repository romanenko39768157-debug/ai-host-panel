# AI-host Panel

Manage local GGUF models and issue API keys for a self-hosted llama.cpp server. One model can have several context sizes and memory settings. The panel groups these profiles by weight file so you can switch profiles and see how much disk space the model actually uses.

[Инструкция на русском](README.ru.md) · [CPU lab](#run-the-cpu-lab) · [Verification](#verify-a-clean-install) · [MIT](LICENSE)

![Russian-language model library with three profiles sharing the same weights and one profile loaded](models.png)

*Offline preview with sample data. Open `static/index.html` directly from disk to explore the Russian UI without installing anything.*

## Run the CPU lab

Use a Linux x86-64 machine with Docker Engine, Compose v2, curl and sha256sum. The lab runs real inference without a GPU, a Hugging Face account or a paid API key. It downloads a 19 MB [Stories test model](https://huggingface.co/ggml-org/models/tree/499bc8821c6b12b4e53c5bffcb21ec206f212d81/tinyllamas), checks its SHA-256 and starts a digest-pinned llama.cpp server.

On a fresh Ubuntu 24.04 machine, install the prerequisites once. Skip this step if Docker and Compose are already installed.

```sh
sudo apt-get update
sudo apt-get install -y --no-install-recommends docker.io docker-compose-v2 curl ca-certificates
sudo systemctl start docker
```

From the downloaded repository, run the following in a private terminal. The second command displays your generated admin password. Omit `sudo` if you already have Docker access.

```sh
sudo sh scripts/quickstart.sh
sudo docker compose -p ai-panel-lab -f compose.cpu.yaml exec -T panel cat /data/initial_admin_password.txt
```

Open [127.0.0.1:18010](http://127.0.0.1:18010). On a remote VM, first run `ssh -N -L 18010:127.0.0.1:18010 user@server` on your laptop. Only the panel publishes a loopback port. The model directory and preset are read-only, and the lab has no Docker socket. Keep the port private. The lab uses HTTP with a local session cookie.

In **API и ключи**, create a key, copy it once and try the following in Bash. Stories is a tiny text completion model. Use the completions endpoint for this example.

```bash
read -rsp 'Lab API key > ' PANEL_KEY
printf '\n'
curl -fsS http://127.0.0.1:18010/v1/completions \
  -H "Authorization: Bearer $PANEL_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"stories","prompt":"Once upon a time","max_tokens":12}'
unset PANEL_KEY
```

## Verify a clean install

Run `sudo sh scripts/check.sh` from a fresh checkout. It includes quickstart. Use a disposable machine or a dedicated Docker environment because it recreates the panel in the **ai-panel-lab** project. The [GitHub Actions workflow](.github/workflows/verify.yml) runs the same check on Ubuntu 24.04 and validates the JavaScript and GPU Compose example.

| What the check exercises | Expected result |
| --- | --- |
| Health, UI files, session and API authentication | Anonymous requests to protected endpoints return 401. Model configuration in the lab returns 403 after login. |
| API key with a daily allowance of one request | The router lists Stories, the first completion produces text and the second returns 429 with a retry delay. |
| Replacement of the panel container | The daily quota and token counters survive. The revoked key then returns 401. |

The [unit tests](tests/test_panel.py) also cover concurrent quota updates, split SSE events, shared model files and KV cache estimates. The CPU check excludes GPU telemetry, downloads through the UI, engine switching and LoRA conversion.

Stop the lab with `sudo docker compose -p ai-panel-lab -f compose.cpu.yaml down`. Append `-v` only to erase its accounts, keys, usage and any interrupted test state. The model remains cached in `.lab/`. A failed checksum requires replacing the cached model.

## How it works

```mermaid
flowchart LR
    Browser -->|Admin session| Panel[FastAPI]
    Client -->|Bearer key| API[OpenAI-compatible /v1]
    API -->|Quota and usage| DB[(SQLite)]
    API -->|JSON or SSE| Router[llama.cpp router]
    Panel -->|Load and unload| Router
    Panel -->|Usage reports| DB
    Router --> GGUF[GGUF weights]
```

- [app.py](app.py) authenticates clients, replaces their credentials with the upstream credentials when configured, and streams responses. Each key can access all models on the active engine.
- [usage.py](usage.py) counts accepted POST requests, including upstream errors. A limit of zero means unlimited. The day resets at midnight UTC+3. Token counts depend on the upstream usage fields. For streams, request `stream_options.include_usage` when supported. SQLite stores aggregates by key and day without prompts or completions.
- The full deployment can download GGUF files, estimate VRAM for weights and KV cache, edit profiles and manage adapters. Run a single Uvicorn worker because background jobs use process-local state.

## Connect an existing GPU server

[compose.example.yaml](compose.example.yaml) is a starting point for an existing NVIDIA host with the NVIDIA Container Toolkit, Docker network and llama.cpp router. Review every mount and container name, back up your presets and data, and configure your own private HTTPS endpoint. The Docker socket grants extensive control over the host. Keep this deployment restricted to trusted administrators. See the [deployment guide in Russian](README.ru.md) for the full setup and optional integrations.

## License

[MIT](LICENSE) covers the project code. Third-party dependencies, container images and separately downloaded model weights have their own terms.
