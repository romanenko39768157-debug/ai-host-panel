#!/usr/bin/env python3
"""Пульт AI-host — минимальная панель управления llama.cpp-router.

Функции:
  * просмотр пресетов models.ini, загрузка/выгрузка через router API;
  * скачивание GGUF с Hugging Face (aria2 + SHA256) и добавление в models.ini;
  * редактирование развесовки (n-gpu-layers, n-cpu-moe, контекст, KV-кэш);
  * API-ключи и OpenAI-совместимый прокси /v1 -> llama.cpp.
"""
from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from usage import Meter, Usage, day_window
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

# ----------------------------------------------------------------------------
# Конфигурация и пути
# ----------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("PANEL_DATA", "/data")).resolve()
MODELS_INI = Path(os.environ.get("MODELS_INI", "/config/models.ini"))
MODELS_ROOT = Path(os.environ.get("MODELS_ROOT", "/models")).resolve()
MODELS_LLM_DIR = MODELS_ROOT / "llm"
LLM_URL = os.environ.get("LLM_ROUTER_URL", "http://llm:8080").rstrip("/")
LLM_CONTAINER = os.environ.get("LLM_CONTAINER", "llm")
API_KEY_FILE = Path(os.environ.get("API_KEY_FILE", "/secrets/api-keys"))
HF_TOKEN_FILE = Path(os.environ.get("HF_TOKEN_FILE", "/secrets/hf-token"))
PUBLIC_URL = os.environ.get("PANEL_PUBLIC_URL", "").rstrip("/")
COOKIE_SECURE = os.environ.get("PANEL_COOKIE_SECURE", "1") not in ("0", "false", "False")
LAB_MODE = os.environ.get("PANEL_LAB") == "1"
HF_BASE = "https://huggingface.co"
COOKIE_NAME = "panel_session"
SESSION_TTL = 30 * 86400
KV_TYPES = ["f16", "f32", "bf16", "q8_0", "q5_1", "q5_0", "q4_1", "q4_0", "iq4_nl"]
FLASH_VALUES = ["auto", "on", "off"]
MODEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
PART_RE = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)

# Движки и LoRA
STRATA_CONTAINER = os.environ.get("STRATA_CONTAINER", "strata")
STRATA_URL = os.environ.get("STRATA_URL", "http://strata:8080").rstrip("/")
STRATA_KEY_FILE = Path(os.environ.get("STRATA_KEY_FILE", "/secrets/strata-key"))
COMFY_CONTAINER = os.environ.get("COMFY_CONTAINER", "comfyui")
HOST_MODELS_ROOT = os.environ.get("HOST_MODELS_ROOT", str(MODELS_ROOT))
LORA_IMAGE = os.environ.get("LORA_IMAGE", "ai-host/lora-converter:local")
ENGINE_FILE = DATA_DIR / "engine.json"
LORA_DIR = MODELS_ROOT / "loras"
LORA_SRC_DIR = MODELS_ROOT / "loras_src"
LORA_META_PATH = DATA_DIR / "loras.json"

DATA_DIR.mkdir(parents=True, exist_ok=True)
MODELS_LLM_DIR.mkdir(parents=True, exist_ok=True)
LORA_DIR.mkdir(parents=True, exist_ok=True)
LORA_SRC_DIR.mkdir(parents=True, exist_ok=True)

# ----------------------------------------------------------------------------
# Маленькие файловые утилиты
# ----------------------------------------------------------------------------
def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, value: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


# ----------------------------------------------------------------------------
# Админ, сессии
# ----------------------------------------------------------------------------
CONFIG_PATH = DATA_DIR / "config.json"


def _init_admin_config() -> dict:
    cfg = _read_json(CONFIG_PATH, {})
    changed = False
    if not isinstance(cfg, dict):
        cfg, changed = {}, True
    if not cfg.get("session_secret"):
        cfg["session_secret"] = secrets.token_hex(32)
        changed = True
    if not cfg.get("password_hash") or not cfg.get("password_salt"):
        password = os.environ.get("PANEL_ADMIN_PASSWORD") or secrets.token_urlsafe(12)
        salt = secrets.token_bytes(16)
        cfg["password_salt"] = salt.hex()
        cfg["password_hash"] = _hash_password(password, salt)
        changed = True
        pwd_file = DATA_DIR / "initial_admin_password.txt"
        pwd_file.write_text(password + "\n", encoding="utf-8")
        try:
            os.chmod(pwd_file, 0o600)
        except OSError:
            pass
    if changed:
        _write_json(CONFIG_PATH, cfg)
    return cfg


CFG = _init_admin_config()


def _session_signature(exp: int) -> str:
    return hmac.new(CFG["session_secret"].encode(), str(exp).encode(), hashlib.sha256).hexdigest()


def _make_session() -> str:
    exp = int(time.time()) + SESSION_TTL
    return f"{exp}.{_session_signature(exp)}"


def _session_ok(token: Optional[str]) -> bool:
    if not token:
        return False
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except Exception:
        return False
    if exp < int(time.time()):
        return False
    expected = _session_signature(exp)
    return hmac.compare_digest(sig, expected)


def _password_ok(password: str) -> bool:
    try:
        salt = bytes.fromhex(CFG["password_salt"])
        return hmac.compare_digest(_hash_password(password, salt), CFG["password_hash"])
    except Exception:
        return False


def require_admin(request: Request) -> None:
    if not _session_ok(request.cookies.get(COOKIE_NAME)):
        raise HTTPException(status_code=401, detail="Требуется вход")
    if LAB_MODE and request.scope["route"].path not in {
        "/api/state", "/api/keys", "/api/keys/{key_id}", "/api/operation/clear",
        "/api/models/{name}/load", "/api/models/{name}/unload",
    }:
        raise HTTPException(status_code=403, detail="В режиме CPU настройки моделей доступны только для чтения")


# ----------------------------------------------------------------------------
# models.ini
# ----------------------------------------------------------------------------
def _read_ini() -> str:
    return MODELS_INI.read_text(encoding="utf-8")


def _write_ini_text(text: str) -> None:
    with MODELS_INI.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _backup_ini() -> None:
    bdir = DATA_DIR / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = bdir / f"models.ini.bak-{stamp}-{secrets.token_hex(2)}"
    shutil.copy2(MODELS_INI, dst)


def _parse_ini(text: Optional[str] = None) -> list[tuple[str, dict[str, str]]]:
    text = _read_ini() if text is None else text
    sections: list[tuple[str, dict[str, str]]] = []
    current: Optional[str] = None
    current_data: dict[str, str] = {}
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith(";") or stripped.startswith("#"):
            continue
        m = re.match(r"^\[([^\]]+)\]\s*$", stripped)
        if m:
            if current is not None:
                sections.append((current, current_data))
            current = m.group(1)
            current_data = {}
            continue
        if current is not None and "=" in raw:
            key, value = raw.split("=", 1)
            current_data[key.strip()] = value.strip()
    if current is not None:
        sections.append((current, current_data))
    return sections


def _sections_map(text: Optional[str] = None) -> dict[str, dict[str, str]]:
    return {name: data for name, data in _parse_ini(text)}


def _managed_names(text: Optional[str] = None) -> set[str]:
    text = _read_ini() if text is None else text
    return set(re.findall(r"^; llm-model:begin (\S+)\s*$", text, re.M))


def _set_section_keys(text: str, section: str, updates: dict[str, Optional[str]]) -> str:
    """Меняет/добавляет/удаляет ключи в секции, сохраняя комментарии и порядок."""
    lines = text.splitlines()
    start = None
    for i, raw in enumerate(lines):
        if re.match(r"^\[" + re.escape(section) + r"\]\s*$", raw):
            start = i
            break
    if start is None:
        raise ValueError(f"Секция [{section}] не найдена в models.ini")
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if re.match(r"^\[[^\]]+\]\s*$", lines[j]):
            end = j
            break
    for key, value in updates.items():
        pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
        idx = next((k for k in range(start + 1, end) if pattern.match(lines[k])), None)
        if value is None or value == "":
            if idx is not None:
                lines.pop(idx)
                end -= 1
        else:
            new_line = f"{key} = {value}"
            if idx is not None:
                lines[idx] = new_line
            else:
                ins = end
                while ins > start + 1:
                    previous = lines[ins - 1].strip()
                    if previous == "" or previous.startswith(";") or previous.startswith("#"):
                        ins -= 1
                    else:
                        break
                lines.insert(ins, new_line)
                end += 1
    result = "\n".join(lines)
    if text.endswith("\n"):
        result += "\n"
    return result


def _remove_managed_section(text: str, name: str) -> str:
    pattern = re.compile(
        r"\n?; llm-model:begin " + re.escape(name) + r"\n.*?; llm-model:end " + re.escape(name) + r"\n",
        re.S,
    )
    result, count = pattern.subn("\n", text)
    if count != 1:
        raise ValueError(f"Модель {name} не найдена среди добавленных через пульт")
    return result


def _append_model_section(name: str, repo: str, quant: str, ctx: int,
                          model_path: str, mmproj_path: Optional[str]) -> None:
    text = _read_ini()
    if not text.endswith("\n"):
        text += "\n"
    lines = [
        "",
        f"; llm-model:begin {name}",
        f"; {repo} {quant}, добавлено {time.strftime('%Y-%m-%d')} через пульт",
        f"[{name}]",
        f"model = {model_path}",
    ]
    if mmproj_path:
        lines.append(f"mmproj = {mmproj_path}")
    lines += [f"c = {ctx}", "parallel = 1", f"; llm-model:end {name}", ""]
    _write_ini_text(text + "\n".join(lines))


def _model_label(name: str) -> str:
    if name == "qwen4-35b-a3b-abliterated":
        return "Qwen4 · быстрый"
    if name == "qwen4-35b-a3b-abliterated-256k":
        return "Qwen4 · 256k"
    if name == "qwen4-35b-a3b-abliterated-1m":
        return "Qwen4 · 1M"
    return name


def _effective_config(section: dict[str, str], glob: dict[str, str]) -> dict[str, str]:
    def pick(key: str) -> str:
        value = section.get(key)
        if value is None or value == "":
            value = glob.get(key, "")
        return value

    return {
        "c": section.get("c", ""),
        "n-gpu-layers": section.get("n-gpu-layers", ""),
        "n-cpu-moe": section.get("n-cpu-moe", ""),
        "cache-type-k": pick("cache-type-k") or "f16",
        "cache-type-v": pick("cache-type-v") or "f16",
        "flash-attn": pick("flash-attn") or "auto",
        "parallel": section.get("parallel", "") or "1",
        "kv-unified": section.get("kv-unified", "") or "auto",
    }


def _model_disk_size(model_path: str) -> int:
    try:
        path = Path(model_path)
        d = path.parent
        if not str(d.resolve()).startswith(str(MODELS_ROOT)):
            return 0
        return sum(f.stat().st_size for f in d.iterdir() if f.is_file())
    except Exception:
        return 0


# ----------------------------------------------------------------------------
# llama.cpp router
# ----------------------------------------------------------------------------
def _router_headers() -> dict[str, str]:
    try:
        for line in API_KEY_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return {"Authorization": f"Bearer {line}"}
    except Exception:
        pass
    return {}


def _router_models() -> list[dict]:
    with httpx.Client(timeout=6.0) as client:
        resp = client.get(f"{LLM_URL}/models", headers=_router_headers())
        resp.raise_for_status()
        data = resp.json()
    return data.get("data", []) if isinstance(data, dict) else []


def _error_text(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return f"HTTP {resp.status_code}: {err.get('message') or err}"
        if err:
            return f"HTTP {resp.status_code}: {err}"
        if isinstance(data, dict) and data.get("message"):
            return f"HTTP {resp.status_code}: {data['message']}"
    except Exception:
        pass
    return f"HTTP {resp.status_code}: {resp.text[:400]}"


def _wait_llm_health(timeout: float = 240.0) -> None:
    deadline = time.time() + timeout
    last_error: Optional[Exception] = None
    while time.time() < deadline:
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(f"{LLM_URL}/health", headers=_router_headers())
                if resp.status_code == 200:
                    return
                last_error = RuntimeError(_error_text(resp))
        except Exception as exc:
            last_error = exc
        time.sleep(1.5)
    raise RuntimeError(f"llm не поднялся за {int(timeout)} секунд: {last_error}")


def _restart_llm() -> None:
    try:
        import docker  # type: ignore
        client = docker.from_env()
        container = client.containers.get(LLM_CONTAINER)
        container.restart(timeout=30)
    except Exception as exc:
        raise RuntimeError(f"не удалось перезапустить контейнер {LLM_CONTAINER}: {exc}") from exc
    _wait_llm_health(240)


def _load_model(name: str) -> None:
    last_error = ""
    for _ in range(5):
        # Роутер держит только одну модель (--models-max 1). Если загружена
        # другая, выгружаем её сами, а не показываем пользователю
        # «model limit reached» при переключении в пульте.
        try:
            for item in _router_models():
                other = item.get("id")
                if not other or other == name:
                    continue
                if (item.get("status") or {}).get("value") in ("loaded", "sleeping"):
                    try:
                        _unload_model(other)
                    except Exception:
                        pass
        except Exception:
            pass
        with httpx.Client(timeout=httpx.Timeout(900.0, connect=6.0)) as client:
            resp = client.post(f"{LLM_URL}/models/load", json={"model": name}, headers=_router_headers())
            if resp.status_code < 400:
                break
            last_error = _error_text(resp)
            detail = last_error.lower()
            if "model limit reached" in detail:
                time.sleep(1.5)
                continue
            # DSH/Open WebUI может загрузить эту же модель через auto-load, пока
            # панель отправляет свой запрос. Для нас это не ошибка: ниже просто
            # дождёмся статуса loaded.
            if any(token in detail for token in ("already running", "already loaded", "already loading")):
                break
            raise RuntimeError(last_error)
    else:
        raise RuntimeError(last_error or "не удалось начать загрузку модели")
    deadline = time.time() + 900
    seen_loading = False
    while time.time() < deadline:
        models = _router_models()
        item = next((m for m in models if m.get("id") == name), None)
        if item:
            status = item.get("status") or {}
            value = status.get("value")
            failed = status.get("failed")
            if value == "loaded":
                return
            if value == "loading":
                seen_loading = True
            if failed or value == "failed":
                raise RuntimeError(str(failed) if isinstance(failed, str) else "модель не загрузилась (смотри docker logs llm)")
            if seen_loading and value in ("unloaded", "sleeping"):
                raise RuntimeError("загрузка прервалась — возможно, не хватило видеопамяти. Смотри docker logs llm")
        else:
            if seen_loading:
                raise RuntimeError("модель исчезла из списка при загрузке")
        time.sleep(1.5)
    raise RuntimeError("модель не загрузилась за 15 минут — смотри docker logs llm")


def _unload_model(name: str) -> None:
    with httpx.Client(timeout=httpx.Timeout(180.0, connect=6.0)) as client:
        resp = client.post(f"{LLM_URL}/models/unload?wait=1", json={"model": name}, headers=_router_headers())
        if resp.status_code >= 400:
            raise RuntimeError(_error_text(resp))


# ----------------------------------------------------------------------------
# Операции над движком (одна за раз)
# ----------------------------------------------------------------------------
OP_MUTEX = threading.Lock()
_operation: dict[str, Any] = {}


def _start_operation(kind: str, model: Optional[str], message: str, func) -> Optional[dict]:
    with OP_MUTEX:
        if _operation and _operation.get("status") == "running":
            return None
        op = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "model": model,
            "message": message,
            "status": "running",
            "error": None,
            "started": time.time(),
            "finished": None,
        }
        _operation.clear()
        _operation.update(op)

    def worker() -> None:
        try:
            result = func()
            with OP_MUTEX:
                _operation["status"] = "done"
                _operation["message"] = result or "Готово"
                _operation["finished"] = time.time()
        except Exception as exc:
            with OP_MUTEX:
                _operation["status"] = "error"
                _operation["error"] = str(exc)
                _operation["finished"] = time.time()

    threading.Thread(target=worker, daemon=True, name=f"op-{kind}").start()
    return op


def _operation_snapshot() -> Optional[dict]:
    with OP_MUTEX:
        return dict(_operation) if _operation else None


def _wait_operation(op_id: str) -> dict:
    while True:
        with OP_MUTEX:
            if _operation.get("id") == op_id and _operation.get("status") != "running":
                return dict(_operation)
        time.sleep(0.4)


# ----------------------------------------------------------------------------
# Движки: llama.cpp и Strata
# ----------------------------------------------------------------------------
ENGINE_MUTEX = threading.Lock()


def _initial_engine() -> str:
    data = _read_json(ENGINE_FILE, {})
    value = data.get("active") if isinstance(data, dict) else None
    return value if value in ("llamacpp", "strata") else "llamacpp"


ACTIVE_ENGINE = _initial_engine()


def _set_active_engine(engine: str) -> None:
    global ACTIVE_ENGINE
    with ENGINE_MUTEX:
        _write_json(ENGINE_FILE, {"active": engine, "updated_at": time.time()})
        ACTIVE_ENGINE = engine


def _strata_api_key() -> str:
    try:
        return STRATA_KEY_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _strata_models() -> list[dict]:
    key = _strata_api_key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(timeout=8.0) as client:
        resp = client.get(f"{STRATA_URL}/v1/models", headers=headers)
        resp.raise_for_status()
        data = resp.json()
    return data.get("data", []) if isinstance(data, dict) else []


def _docker_engine_status() -> dict[str, Optional[bool]]:
    result = {"llamacpp": None, "strata": None, "comfyui": None}
    try:
        import docker  # type: ignore
        client = docker.from_env()
    except Exception:
        return result
    for key, name in (("llamacpp", LLM_CONTAINER), ("strata", STRATA_CONTAINER), ("comfyui", COMFY_CONTAINER)):
        try:
            result[key] = client.containers.get(name).status == "running"
        except Exception:
            result[key] = None
    client.close()
    return result


def _container_action(name: str, action: str) -> None:
    try:
        import docker  # type: ignore
        client = docker.from_env()
        container = client.containers.get(name)
        if action == "start":
            if container.status != "running":
                container.start()
        elif action == "stop":
            if container.status == "running":
                container.stop(timeout=30)
        else:
            raise ValueError(action)
    except Exception as exc:
        raise RuntimeError(f"не удалось {action} контейнер {name}: {exc}") from exc


def _wait_strata(timeout: float = 240.0) -> None:
    deadline = time.time() + timeout
    last_error: Optional[Exception] = None
    while time.time() < deadline:
        try:
            if _strata_models():
                return
        except Exception as exc:
            last_error = exc
        time.sleep(1.5)
    raise RuntimeError(f"Strata не поднялась за {int(timeout)} секунд: {last_error}")


def _set_operation_message(message: str) -> None:
    with OP_MUTEX:
        if _operation:
            _operation["message"] = message


def _switch_engine(target: str) -> str:
    if target == "strata":
        _set_operation_message("Останавливаю llama.cpp и генерацию картинок…")
        _container_action(LLM_CONTAINER, "stop")
        _container_action(COMFY_CONTAINER, "stop")
        _set_operation_message("Запускаю Strata и жду загрузку модели (это может занять около минуты)…")
        _container_action(STRATA_CONTAINER, "start")
        _wait_strata(240)
        _set_active_engine("strata")
        return "Движок Strata запущен"
    _set_operation_message("Останавливаю Strata…")
    _container_action(STRATA_CONTAINER, "stop")
    _set_operation_message("Запускаю llama.cpp…")
    _container_action(LLM_CONTAINER, "start")
    _wait_llm_health(240)
    _container_action(COMFY_CONTAINER, "start")
    _set_active_engine("llamacpp")
    return "Движок llama.cpp запущен"


def _switch_engine_safe(target: str) -> str:
    previous = ACTIVE_ENGINE
    try:
        return _switch_engine(target)
    except Exception:
        # Пытаемся вернуть предыдущий движок, чтобы не оставить сервер без модели.
        try:
            if previous == "llamacpp":
                _container_action(STRATA_CONTAINER, "stop")
                _container_action(LLM_CONTAINER, "start")
                _container_action(COMFY_CONTAINER, "start")
                _wait_llm_health(120)
            elif previous == "strata":
                _container_action(LLM_CONTAINER, "stop")
                _container_action(COMFY_CONTAINER, "stop")
                _container_action(STRATA_CONTAINER, "start")
                _wait_strata(120)
        except Exception:
            pass
        raise


def _require_llamacpp() -> None:
    if ACTIVE_ENGINE != "llamacpp":
        raise HTTPException(409, "Сейчас активен движок Strata. Переключи движок на llama.cpp на вкладке «Движки».")


def _has_active_model_downloads() -> bool:
    with DL_LOCK:
        return any(job.get("status") not in ("done", "error") for job in DOWNLOADS.values())


# ----------------------------------------------------------------------------
# GPU / NVML
# ----------------------------------------------------------------------------
_nvml_state: dict[str, Any] = {"ready": False, "handle": None, "error": None}
_nvml_lock = threading.Lock()


def _gpu_info() -> Optional[dict]:
    with _nvml_lock:
        try:
            import pynvml  # type: ignore
            if not _nvml_state["ready"]:
                pynvml.nvmlInit()
                _nvml_state["handle"] = pynvml.nvmlDeviceGetHandleByIndex(0)
                _nvml_state["ready"] = True
            handle = _nvml_state["handle"]
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8", "replace")
            data: dict[str, Any] = {
                "name": str(name),
                "used_mb": round(mem.used / 1048576, 1),
                "total_mb": round(mem.total / 1048576, 1),
            }
            try:
                data["temp_c"] = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            except Exception:
                pass
            try:
                data["power_w"] = round(pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 1)
            except Exception:
                pass
            try:
                data["util"] = pynvml.nvmlDeviceGetUtilizationRates(handle).gpu
            except Exception:
                pass
            return data
        except Exception as exc:
            _nvml_state["error"] = str(exc)
            return None


# ----------------------------------------------------------------------------
# API-ключи
# ----------------------------------------------------------------------------
USAGE = Usage(DATA_DIR / "usage.sqlite3")
KEYS_PATH = DATA_DIR / "keys.json"
KEYS_LOCK = threading.RLock()
KEYS: list[dict[str, Any]] = []


def _load_keys() -> None:
    global KEYS
    data = _read_json(KEYS_PATH, [])
    if isinstance(data, dict) and isinstance(data.get("keys"), list):
        data = data["keys"]
    KEYS = data if isinstance(data, list) else []


def _save_keys_locked() -> None:
    _write_json(KEYS_PATH, KEYS)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _public_key(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry.get("id"),
        "name": entry.get("name"),
        "prefix": entry.get("prefix"),
        "created_at": entry.get("created_at"),
        "last_used_at": entry.get("last_used_at"),
        "daily_limit": entry.get("daily_limit", 0),
    }


def _keys_snapshot() -> list[dict[str, Any]]:
    with KEYS_LOCK:
        return sorted((_public_key(e) for e in KEYS), key=lambda e: e.get("created_at") or 0, reverse=True)


def _create_key(name: str, daily_limit: int = 0) -> tuple[str, dict[str, Any]]:
    token = "sk-aih-" + secrets.token_urlsafe(24)
    entry = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "daily_limit": daily_limit,
        "prefix": token[:14] + "…",
        "hash": _hash_token(token),
        "created_at": int(time.time()),
        "last_used_at": None,
    }
    with KEYS_LOCK:
        KEYS.append(entry)
        _save_keys_locked()
        return token, _public_key(entry)


def _delete_key(key_id: str) -> bool:
    with KEYS_LOCK:
        before = len(KEYS)
        KEYS[:] = [e for e in KEYS if e.get("id") != key_id]
        if len(KEYS) == before:
            return False
        _save_keys_locked()
        return True


def _find_key(token: str) -> Optional[dict[str, Any]]:
    if not token:
        return None
    digest = _hash_token(token)
    with KEYS_LOCK:
        for entry in KEYS:
            stored = entry.get("hash") or ""
            if stored and hmac.compare_digest(stored, digest):
                now = int(time.time())
                last = int(entry.get("last_used_at") or 0)
                if now - last > 60:
                    entry["last_used_at"] = now
                    _save_keys_locked()
                return entry
    return None


_load_keys()

# ----------------------------------------------------------------------------
# Hugging Face
# ----------------------------------------------------------------------------
def _hf_token() -> Optional[str]:
    try:
        token = HF_TOKEN_FILE.read_text(encoding="utf-8").strip()
        return token or None
    except Exception:
        return None


def _hf_headers() -> dict[str, str]:
    headers = {"User-Agent": "ai-host-panel/1.0"}
    token = _hf_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _hf_get(path: str, timeout: float = 60.0) -> httpx.Response:
    last_error: Optional[Exception] = None
    for attempt in range(4):
        try:
            resp = httpx.get(HF_BASE + path, headers=_hf_headers(), timeout=timeout, follow_redirects=True)
            if resp.status_code in (401, 403):
                raise HTTPException(502, "Hugging Face: нет доступа к репозиторию (закрытый или не принята лицензия). Проверь токен в ~/.hf-token.")
            if resp.status_code == 404:
                raise HTTPException(404, "Репозиторий или файл не найден на Hugging Face.")
            if resp.status_code >= 400:
                last_error = RuntimeError(_error_text(resp))
            else:
                return resp
        except HTTPException:
            raise
        except Exception as exc:
            last_error = exc
        time.sleep(1 + attempt)
    raise HTTPException(502, f"Hugging Face не отвечает: {last_error}")


def _normalize_repo(value: str) -> Optional[str]:
    value = (value or "").strip()
    if not value:
        return None
    m = re.match(r"^https?://huggingface\.co/([^/?#]+/[^/?#]+)", value)
    if m:
        return m.group(1).strip("/")
    if re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", value):
        return value
    return None


def _repo_ggufs(repo: str) -> list[dict]:
    quoted = urllib.parse.quote(repo, safe="/")
    data = _hf_get(f"/api/models/{quoted}/tree/main?recursive=true", timeout=60).json()
    return [f for f in data if isinstance(f, dict) and f.get("type") == "file" and str(f.get("path", "")).lower().endswith(".gguf")]


def _group_key(path: str) -> str:
    base = os.path.basename(path)
    base = PART_RE.sub(".gguf", base)
    return os.path.join(os.path.dirname(path), base)


def _is_aux(path: str) -> bool:
    low = path.lower()
    base = os.path.basename(low)
    if "mmproj" in base:
        return True
    dirs = low.split("/")[:-1]
    if any(part in ("mtp", "draft", "dflash", "dspark", "lora", "lora_adapters", "adapter", "adapters", "imatrix", "patch") for part in dirs):
        return True
    # LoRA-адаптеры, черновики, MTP-головы, imatrix и патчи не являются полноценными моделями.
    markers = ("lora", "adapter", "mmproj", "draft", "dflash", "dspark", "mtp", "nextn", "imatrix", "patch", "calib")
    if any(marker in base for marker in markers):
        return True
    return bool(re.search(r"(^|[-_.])ple([-_.]|$)", base))


def _quant_of(path: str) -> str:
    base = os.path.basename(_group_key(path))[:-5]
    m = re.search(r"(?i)((?:UD-)?(?:[IT]?Q\d[A-Z0-9_]*|BF16|F16|F32|MXFP4[A-Z0-9_]*|NVFP4))$", base)
    return m.group(1) if m else base


def _sha_of_file(meta: dict) -> Optional[str]:
    return (meta.get("lfs") or {}).get("oid") or meta.get("oid")


def _lfs_sha(meta: dict) -> Optional[str]:
    return (meta.get("lfs") or {}).get("oid")


def _repo_groups(repo: str) -> tuple[list[dict], list[dict]]:
    files = _repo_ggufs(repo)
    groups: dict[str, dict] = {}
    for f in files:
        if _is_aux(f.get("path", "")):
            continue
        key = _group_key(f["path"])
        g = groups.setdefault(key, {"path": key, "quant": _quant_of(f["path"]), "size": 0, "parts": 0, "files": []})
        g["size"] += int(f.get("size") or 0)
        g["parts"] += 1
        g["files"].append(f)
    # Совсем мелкие .gguf обычно оказываются LoRA-адаптерами, patch-файлами или
    # служебными таблицами без говорящего имени — для основной модели их отбрасываем.
    quants = sorted((g for g in groups.values() if g["size"] >= 200_000_000), key=lambda g: g["size"])
    duplicate_names = {name for name, count in Counter(g["quant"] for g in quants).items() if count > 1}
    used_labels: set[str] = set()
    for g in quants:
        base_name = g["quant"]
        if base_name in duplicate_names:
            parent = os.path.dirname(g["path"]) or "root"
            label = f"{base_name} [{parent}]"
        else:
            label = base_name
        if label in used_labels:
            stem = os.path.splitext(os.path.basename(g["path"]))[0]
            label = f"{label} · {stem}"
        suffix = 2
        unique_label = label
        while unique_label in used_labels:
            unique_label = f"{label} #{suffix}"
            suffix += 1
        used_labels.add(unique_label)
        g["quant"] = unique_label
    mmprojs = [f for f in files if "mmproj" in os.path.basename(f.get("path", "")).lower()]
    mmprojs.sort(key=lambda f: (0 if "f16" in os.path.basename(f["path"]).lower() else 1 if "bf16" in os.path.basename(f["path"]).lower() else 2, int(f.get("size") or 0)))
    return quants, mmprojs


def _fit_label(size: int, gpu: Optional[dict]) -> str:
    capacity = (gpu or {}).get("total_mb", 0) * 1048576
    if not capacity or size <= 0:
        return "unknown"
    return "fits" if size <= capacity else "spills"


def _cache_bytes(config: dict, defaults: dict) -> Optional[dict]:
    """Estimate standard full-attention layers. Skip unsupported cache layouts."""
    if not isinstance(config, dict):
        return None
    c = config.get("text_config", config)
    if not isinstance(c, dict) or c.get("kv_lora_rank"):
        return None
    try:
        layers = int(c["num_hidden_layers"])
        heads = int(c["num_attention_heads"])
        kv = int(c.get("num_key_value_heads", heads))
        dim = int(c.get("head_dim") or int(c["hidden_size"]) // heads)
        if not (0 < layers <= 1024 and 0 < kv <= heads <= 4096 and 0 < dim <= 4096):
            return None
        if c.get("layer_types"):
            layers = c["layer_types"].count("full_attention")
        elif c.get("full_attention_interval"):
            layers //= int(c["full_attention_interval"])
        if layers <= 0:
            return None
        sizes = {"f32": 4, "f16": 2, "bf16": 2, "q8_0": 34/32, "q4_0": 18/32,
                 "q4_1": 20/32, "q5_0": 22/32, "q5_1": 24/32}
        k, v = (defaults.get("cache-type-" + part, "f16") for part in ("k", "v"))
        return {"bytes_per_token": math.ceil(layers * kv * dim * (sizes[k] + sizes[v])),
                "types": f"{k}/{v}"}
    except (AttributeError, LookupError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def _hf_cache_estimate(repo: str) -> Optional[dict]:
    # GGUF repos often omit config.json. Try the linked base model once.
    if not re.fullmatch(r"[a-zA-Z0-9_-][.A-Za-z0-9_-]*/[a-zA-Z0-9_-][.A-Za-z0-9_-]*", repo):
        return None
    def read(path):
        with httpx.stream("GET", HF_BASE + path, headers=_hf_headers(), follow_redirects=True,
                          timeout=3) as response:
            if response.status_code != 200:
                return {}
            buf = bytearray()
            for chunk in response.iter_bytes():
                buf.extend(chunk)
                if len(buf) > 1024 * 1024:
                    return {}
            data = json.loads(buf)
            return data if isinstance(data, dict) else {}
    try:
        cfg = read(f"/{repo}/resolve/main/config.json")
        if not cfg:
            card = read(f"/api/models/{repo}?expand[]=cardData").get("cardData") or {}
            base = card.get("base_model")
            if isinstance(base, list) and len(base) == 1:
                base = base[0]
            if isinstance(base, str) and base != repo and _normalize_repo(base) == base:
                cfg = read(f"/{base}/resolve/main/config.json")
        return _cache_bytes(cfg, dict(_parse_ini()).get("*", {}))
    except (httpx.HTTPError, ValueError, AttributeError, OSError, RecursionError):
        return None


_HF_SUMMARY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_HF_SUMMARY_LOCK = threading.Lock()


def _repo_summary(repo: str) -> dict[str, Any]:
    now = time.time()
    with _HF_SUMMARY_LOCK:
        cached = _HF_SUMMARY_CACHE.get(repo)
        if cached and now - cached[0] < 600:
            return dict(cached[1])
    quants, mmprojs = _repo_groups(repo)
    best = None
    if quants:
        gpu = _gpu_info()
        g = quants[0]
        best = {"quant": g["quant"], "size": g["size"], "parts": g["parts"], "fits": _fit_label(g["size"], gpu)}
    summary = {
        "min_quant": best,
        "fit_possible": bool(best and best["fits"] == "fits"),
        "has_vision": bool(mmprojs),
    }
    with _HF_SUMMARY_LOCK:
        _HF_SUMMARY_CACHE[repo] = (now, summary)
        if len(_HF_SUMMARY_CACHE) > 500:
            cutoff = now - 600
            for key in [k for k, (ts, _) in _HF_SUMMARY_CACHE.items() if ts < cutoff]:
                _HF_SUMMARY_CACHE.pop(key, None)
    return dict(summary)


def _enrich_search_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not results:
        return results

    def work(item: dict[str, Any]) -> dict[str, Any]:
        try:
            item.update(_repo_summary(item["id"]))
        except Exception:
            item.update({"min_quant": None, "fit_possible": False, "has_vision": False})
        return item

    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(work, results))


def _resolve_hf_files(repo: str, quant: str, include_mmproj: bool) -> tuple[list[dict], Optional[dict]]:
    quants, mmprojs = _repo_groups(repo)
    matches = [q for q in quants if q["quant"] == quant]
    if not matches:
        raise HTTPException(400, f"Квант {quant} не найден в {repo}")
    if len(matches) > 1:
        raise HTTPException(400, f"Квант {quant} подходит к нескольким файлам — уточни название")
    files = [dict(f) for f in matches[0]["files"]]
    mmproj = dict(mmprojs[0]) if include_mmproj and mmprojs else None
    return files, mmproj


# ----------------------------------------------------------------------------
# Загрузки
# ----------------------------------------------------------------------------
DL_LOCK = threading.RLock()
DOWNLOADS: dict[str, dict[str, Any]] = {}


def _job_public(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job.get("id"),
        "name": job.get("name"),
        "repo": job.get("repo"),
        "quant": job.get("quant"),
        "status": job.get("status"),
        "total_bytes": job.get("total_bytes", 0),
        "downloaded_bytes": job.get("downloaded_bytes", 0),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
    }


def _downloads_snapshot() -> list[dict[str, Any]]:
    now = time.time()
    with DL_LOCK:
        result = []
        for job in list(DOWNLOADS.values()):
            if job.get("status") == "done":
                continue
            if job.get("status") == "error" and now - float(job.get("finished_at") or now) > 3600:
                continue
            result.append(_job_public(job))
        return result


def _update_job(job_id: str, **fields: Any) -> None:
    with DL_LOCK:
        job = DOWNLOADS.get(job_id)
        if job is not None:
            job.update(fields)


def _written_bytes(directory: Path) -> int:
    total = 0
    try:
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            if entry.name.startswith(".aria2") or entry.name.endswith(".aria2"):
                continue
            st = entry.stat()
            blocks = getattr(st, "st_blocks", 0) * 512
            total += min(st.st_size, blocks) if blocks else 0
    except Exception:
        pass
    return total


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _append_config_and_restart(name: str, repo: str, quant: str, ctx: int,
                               main_path: str, mmproj_path: Optional[str]) -> str:
    _backup_ini()
    _append_model_section(name, repo, quant, ctx, main_path, mmproj_path)
    _restart_llm()
    return f"Модель {name} добавлена"


def _download_worker(job_id: str) -> None:
    with DL_LOCK:
        job = dict(DOWNLOADS[job_id])
    name = job["name"]
    repo = job["repo"]
    quant = job["quant"]
    ctx = job["ctx"]
    files = job["files"]
    mmproj = job.get("mmproj")
    all_files = list(files) + ([mmproj] if mmproj else [])
    total = int(job["total_bytes"])
    dest = Path(job["dest"])
    try:
        dest.mkdir(parents=True, exist_ok=True)
        list_file = dest / ".aria2-list"
        with list_file.open("w", encoding="utf-8") as fh:
            token = _hf_token()
            for f in all_files:
                url = f"{HF_BASE}/{repo}/resolve/main/{urllib.parse.quote(f['path'])}"
                fh.write(f"{url}\n  dir={dest}\n  out={os.path.basename(f['path'])}\n")
                if token:
                    fh.write(f"  header=Authorization: Bearer {token}\n")
        try:
            os.chmod(list_file, 0o600)
        except OSError:
            pass
        log_file = dest / ".aria2-log"
        _update_job(job_id, status="downloading", phase="downloading")
        cmd = [
            "aria2c", "-i", str(list_file), "-x", "8", "-s", "8", "-j", "2",
            "--continue=true", "--max-tries=0", "--retry-wait=5",
            "--lowest-speed-limit=200K", "--summary-interval=30",
            "--console-log-level=warn", "--file-allocation=none",
            "--auto-file-renaming=false",
        ]
        with log_file.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT)
            last_progress_update = 0.0
            while proc.poll() is None:
                now = time.time()
                if now - last_progress_update >= 0.8:
                    _update_job(job_id, downloaded_bytes=min(total, _written_bytes(dest)))
                    last_progress_update = now
                time.sleep(0.3)
            code = proc.returncode
        _update_job(job_id, downloaded_bytes=total if code == 0 else min(total, _written_bytes(dest)))
        try:
            list_file.unlink()
        except OSError:
            pass
        if code != 0:
            tail = ""
            try:
                tail = log_file.read_text(encoding="utf-8", errors="replace")[-600:]
                tail = re.sub(r"\x1b\[[0-9;]*m", "", tail).strip()
            except Exception:
                pass
            raise RuntimeError(f"aria2 завершился с кодом {code}. {tail}")
        _update_job(job_id, status="verifying", phase="verifying")
        for f in all_files:
            expected = _sha_of_file(f)
            path = dest / os.path.basename(f["path"])
            if not path.is_file():
                raise RuntimeError(f"файл не скачался: {path.name}")
            if expected and _sha256_file(path) != expected:
                raise RuntimeError(f"SHA256 не совпал: {path.name}")
        _update_job(job_id, status="adding", phase="adding", downloaded_bytes=total)
        model_path = f"/models/llm/{name}/{os.path.basename(files[0]['path'])}"
        mmproj_path = f"/models/llm/{name}/{os.path.basename(mmproj['path'])}" if mmproj else None
        while True:
            op = _start_operation(
                "add", name, f"Добавляю модель {name} и перезапускаю движок…",
                lambda: _append_config_and_restart(name, repo, quant, ctx, model_path, mmproj_path),
            )
            if op is not None:
                break
            time.sleep(0.5)
        result = _wait_operation(op["id"])
        if result.get("status") == "error":
            raise RuntimeError(result.get("error") or "не удалось добавить модель")
        _update_job(job_id, status="done", phase="done", downloaded_bytes=total, finished_at=time.time())
    except Exception as exc:
        _update_job(job_id, status="error", phase="error", error=str(exc), finished_at=time.time())


# ----------------------------------------------------------------------------
# LoRA-адаптеры
# ----------------------------------------------------------------------------
LORA_LOCK = threading.RLock()
LORA_JOBS_LOCK = threading.RLock()
LORA_JOBS: dict[str, dict[str, Any]] = {}


def _load_loras_meta() -> list[dict[str, Any]]:
    data = _read_json(LORA_META_PATH, [])
    if isinstance(data, dict) and isinstance(data.get("loras"), list):
        data = data["loras"]
    return data if isinstance(data, list) else []


LORAS: list[dict[str, Any]] = _load_loras_meta()


def _save_loras_locked() -> None:
    _write_json(LORA_META_PATH, LORAS)


def _lora_entries_from_section(section: dict[str, str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []

    def add(raw: str, default_scale: float) -> None:
        for part in (raw or "").split(","):
            part = part.strip()
            if not part:
                continue
            path = part
            scale = default_scale
            m = re.match(r"^(.*):([0-9]*\.?[0-9]+)$", part)
            if m:
                path = m.group(1).strip()
                try:
                    scale = float(m.group(2))
                except ValueError:
                    scale = default_scale
            if path:
                entries.append({"path": path, "file": os.path.basename(path), "scale": scale})

    if section.get("lora-scaled"):
        add(section.get("lora-scaled", ""), 1.0)
    if section.get("lora"):
        add(section.get("lora", ""), 1.0)
    return entries


def _loras_snapshot(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    usage: dict[str, set[str]] = {}
    for model in models:
        for entry in (model.get("config") or {}).get("loras", []) or []:
            file = entry.get("file")
            if file:
                usage.setdefault(file, set()).add(model.get("label") or model.get("id") or "")
    with LORA_LOCK:
        result = []
        for item in LORAS:
            file = str(item.get("file") or "")
            path = LORA_DIR / file
            public = {
                "id": item.get("id"),
                "name": item.get("name") or file,
                "file": file,
                "size": int(item.get("size") or (path.stat().st_size if path.is_file() else 0)),
                "created_at": item.get("created_at"),
                "kind": item.get("kind"),
                "source": item.get("source"),
                "base_model": item.get("base_model"),
                "used_by": sorted(usage.get(file, set())),
                "exists": path.is_file(),
            }
            result.append(public)
        return sorted(result, key=lambda x: x.get("created_at") or 0, reverse=True)


def _lora_job_public(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job.get("id"),
        "name": job.get("name"),
        "repo": job.get("repo"),
        "kind": job.get("kind"),
        "status": job.get("status"),
        "total_bytes": job.get("total_bytes", 0),
        "downloaded_bytes": job.get("downloaded_bytes", 0),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
    }


def _lora_jobs_snapshot() -> list[dict[str, Any]]:
    now = time.time()
    with LORA_JOBS_LOCK:
        result = []
        for job in list(LORA_JOBS.values()):
            if job.get("status") == "done":
                continue
            if job.get("status") == "error" and now - float(job.get("finished_at") or now) > 3600:
                continue
            result.append(_lora_job_public(job))
        return result


def _lora_job_update(job_id: str, **fields: Any) -> None:
    with LORA_JOBS_LOCK:
        job = LORA_JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _hf_tree_files(repo: str) -> list[dict]:
    quoted = urllib.parse.quote(repo, safe="/")
    data = _hf_get(f"/api/models/{quoted}/tree/main?recursive=true", timeout=60).json()
    return [f for f in data if isinstance(f, dict) and f.get("type") == "file"]


def _hf_file_url(repo: str, path: str) -> str:
    return f"{HF_BASE}/{repo}/resolve/main/{urllib.parse.quote(path)}"


def _download_http_file(url: str, dest: Path, expected_sha: Optional[str] = None,
                        progress_cb=None, timeout: float = 180.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with httpx.stream(
            "GET", url, headers=_hf_headers(), follow_redirects=True,
            timeout=httpx.Timeout(connect=20.0, read=timeout, write=60.0, pool=10.0),
        ) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(_error_text(resp))
            total = int(resp.headers.get("content-length") or 0)
            done = 0
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    if chunk:
                        fh.write(chunk)
                        done += len(chunk)
                        if progress_cb:
                            progress_cb(done, total)
        if expected_sha and _sha256_file(tmp) != expected_sha:
            raise RuntimeError("SHA256 не совпал — файл повреждён или изменился на Hugging Face")
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _inspect_lora_repo(repo: str) -> dict[str, Any]:
    files = _hf_tree_files(repo)
    file_map = {f.get("path", ""): f for f in files}
    ggufs = sorted(
        [f for f in files if str(f.get("path", "")).lower().endswith(".gguf")],
        key=lambda f: int(f.get("size") or 0),
    )
    pefts: list[dict[str, Any]] = []
    for cfg_file in files:
        path = str(cfg_file.get("path", ""))
        if os.path.basename(path) != "adapter_config.json":
            continue
        directory = os.path.dirname(path)
        base_prefix = f"{directory}/" if directory else ""
        weight_path = None
        for candidate in ("adapter_model.safetensors", "adapter_model.bin"):
            candidate_path = base_prefix + candidate
            if candidate_path in file_map:
                weight_path = candidate_path
                break
        index_path = base_prefix + "adapter_model.safetensors.index.json"
        has_index = index_path in file_map
        base_model: Optional[str] = None
        rank: Optional[int] = None
        alpha: Optional[Any] = None
        try:
            cfg = _hf_get(f"/{repo}/raw/main/{urllib.parse.quote(path)}", timeout=20).json()
            base_model = cfg.get("base_model_name_or_path")
            rank = cfg.get("r")
            alpha = cfg.get("lora_alpha")
        except Exception:
            pass
        size = int(cfg_file.get("size") or 0) + int((file_map.get(weight_path) or {}).get("size") or 0)
        reason = None
        supported = True
        if not weight_path:
            supported = False
            reason = "найден только шардированный adapter (index) — такие LoRA пока не поддерживаются" if has_index else "не найден adapter_model.safetensors или adapter_model.bin"
        peft_files = [{
            "path": path,
            "size": int(cfg_file.get("size") or 0),
            "sha256": _lfs_sha(cfg_file),
        }]
        if weight_path:
            peft_files.append({
                "path": weight_path,
                "size": int((file_map.get(weight_path) or {}).get("size") or 0),
                "sha256": _lfs_sha(file_map.get(weight_path) or {}),
            })
        pefts.append({
            "name": os.path.basename(directory) if directory else repo.split("/")[-1],
            "dir": directory,
            "config_path": path,
            "weights_path": weight_path,
            "weights_size": int((file_map.get(weight_path) or {}).get("size") or 0),
            "config_size": int(cfg_file.get("size") or 0),
            "files": peft_files,
            "base_model": base_model,
            "rank": rank,
            "alpha": alpha,
            "size": size,
            "supported": supported,
            "reason": reason,
        })
    return {
        "repo": repo,
        "ggufs": [{
            "name": os.path.basename(f["path"]),
            "path": f["path"],
            "size": int(f.get("size") or 0),
            "sha256": _lfs_sha(f),
        } for f in ggufs],
        "pefts": pefts,
    }


def _run_lora_converter(job_id: str, name: str, src_dir: Path, base_model: Optional[str]) -> None:
    try:
        import docker  # type: ignore
        client = docker.from_env()
    except Exception as exc:
        raise RuntimeError(f"Docker недоступен: {exc}") from exc
    out_path = LORA_DIR / f"{name}.gguf"
    command = ["--outfile", f"/models/loras/{name}.gguf", "--outtype", "f16"]
    if base_model:
        command += ["--base-model-id", base_model]
    command.append(f"/models/loras_src/{src_dir.name}")
    env = {"HF_HUB_DISABLE_TELEMETRY": "1"}
    token = _hf_token()
    if token:
        env["HF_TOKEN"] = token
    container = None
    try:
        container = client.containers.run(
            LORA_IMAGE,
            command=command,
            volumes={HOST_MODELS_ROOT: {"bind": "/models", "mode": "rw"}},
            environment=env,
            detach=True,
            name=f"lora-convert-{job_id}",
        )
        result = container.wait(timeout=1800)
        logs = container.logs().decode("utf-8", "replace")
        if int(result.get("StatusCode", 1)) != 0:
            tail = re.sub(r"\x1b\[[0-9;]*m", "", logs[-1500:]).strip()
            raise RuntimeError(f"конвертер LoRA завершился с ошибкой: {tail}")
        if not out_path.is_file() or out_path.stat().st_size == 0:
            raise RuntimeError("конвертер завершился, но GGUF-файл не появился")
    except docker.errors.ImageNotFound as exc:  # type: ignore[attr-defined]
        raise RuntimeError(f"образ конвертера {LORA_IMAGE} не найден — его нужно собрать (Dockerfile.lora-converter)") from exc
    except Exception as exc:
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(f"не удалось сконвертировать LoRA: {exc}") from exc
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass


def _lora_add_metadata(entry: dict[str, Any]) -> None:
    with LORA_LOCK:
        LORAS[:] = [item for item in LORAS if item.get("file") != entry.get("file")]
        LORAS.append(entry)
        _save_loras_locked()


def _lora_worker(job_id: str) -> None:
    with LORA_JOBS_LOCK:
        job = dict(LORA_JOBS[job_id])
    name = job["name"]
    repo = job["repo"]
    kind = job["kind"]
    src_dir = LORA_SRC_DIR / job_id
    out_path = LORA_DIR / f"{name}.gguf"
    try:
        if kind == "gguf":
            file_meta = job["file"]
            total = int(file_meta.get("size") or 0)
            _lora_job_update(job_id, status="downloading", downloaded_bytes=0)
            _download_http_file(
                _hf_file_url(repo, file_meta["path"]), out_path,
                expected_sha=file_meta.get("sha256") or _lfs_sha(file_meta),
                progress_cb=lambda done, _total: _lora_job_update(job_id, downloaded_bytes=min(total, done) if total else done),
            )
            _lora_add_metadata({
                "id": job_id,
                "name": name,
                "file": out_path.name,
                "size": out_path.stat().st_size,
                "created_at": time.time(),
                "kind": "gguf",
                "source": f"{repo}/{file_meta['path']}",
                "base_model": None,
            })
            _lora_job_update(job_id, downloaded_bytes=total, status="done", finished_at=time.time())
            return
        # PEFT safetensors/bin -> GGUF
        src_dir.mkdir(parents=True, exist_ok=True)
        files = job["files"]
        total = sum(int(f.get("size") or 0) for f in files)
        done_base = 0
        for f in files:
            local_name = os.path.basename(f["path"])
            _lora_job_update(job_id, status="downloading")
            base = done_base

            def cb(done: int, _total: int, base=base) -> None:
                _lora_job_update(job_id, downloaded_bytes=min(total, base + done))

            _download_http_file(
                _hf_file_url(repo, f["path"]), src_dir / local_name,
                expected_sha=f.get("sha256") or _lfs_sha(f),
                progress_cb=cb,
            )
            done_base += int(f.get("size") or 0)
        _lora_job_update(job_id, downloaded_bytes=total, status="converting")
        _run_lora_converter(job_id, name, src_dir, job.get("base_model"))
        _lora_add_metadata({
            "id": job_id,
            "name": name,
            "file": out_path.name,
            "size": out_path.stat().st_size,
            "created_at": time.time(),
            "kind": "peft",
            "source": f"{repo}/{job.get('dir') or ''}".rstrip("/"),
            "base_model": job.get("base_model"),
        })
        _lora_job_update(job_id, status="done", finished_at=time.time())
    except Exception as exc:
        _lora_job_update(job_id, status="error", error=str(exc), finished_at=time.time())
    finally:
        shutil.rmtree(src_dir, ignore_errors=True)


def _lora_usage(file_names: set[str]) -> dict[str, list[str]]:
    usage: dict[str, list[str]] = {}
    for name, section in _parse_ini():
        if name == "*":
            continue
        for entry in _lora_entries_from_section(section):
            file = entry.get("file")
            if file in file_names:
                usage.setdefault(file, []).append(name)
    return usage


# ----------------------------------------------------------------------------
# FastAPI
# ----------------------------------------------------------------------------
app = FastAPI(title="Пульт AI-host", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/healthz")
def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/session")
def api_session(request: Request) -> dict[str, bool]:
    return {"authenticated": _session_ok(request.cookies.get(COOKIE_NAME))}


@app.post("/api/login")
def api_login(payload: dict, response: Response) -> dict[str, bool]:
    password = str(payload.get("password") or "")
    if not _password_ok(password):
        raise HTTPException(status_code=401, detail="Неверный пароль")
    response.set_cookie(
        COOKIE_NAME, _make_session(), max_age=SESSION_TTL, httponly=True,
        samesite="lax", secure=COOKIE_SECURE, path="/",
    )
    return {"ok": True}


@app.post("/api/logout")
def api_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/state")
def api_state(_: None = Depends(require_admin), view: str = "all") -> dict[str, Any]:
    text = _read_ini()
    parsed = _parse_ini(text)
    glob = dict(parsed).get("*", {})
    managed = _managed_names(text)
    sizes = {}

    active_engine = ACTIVE_ENGINE
    statuses: dict[str, dict] = {}
    engine_ok = True
    strata_models: list[dict] = []
    if active_engine == "strata":
        try:
            strata_models = _strata_models()
            engine_ok = True
        except Exception:
            engine_ok = False
    else:
        try:
            for item in _router_models():
                if isinstance(item, dict) and item.get("id"):
                    statuses[item["id"]] = item
        except Exception:
            engine_ok = False

    models: list[dict[str, Any]] = []
    for name, section in parsed:
        if name == "*":
            continue
        router_item = statuses.get(name) or {}
        router_status = router_item.get("status") if isinstance(router_item, dict) else None
        if not isinstance(router_status, dict):
            router_status = {}
        value = str(router_status.get("value") or "unloaded")
        failed = router_status.get("failed")
        error: Optional[str] = None
        if failed:
            error = failed if isinstance(failed, str) else "модель не загрузилась"
        status = "error" if (failed or value == "failed") else value
        if active_engine == "llamacpp" and not engine_ok:
            status = "unknown"
        cfg = _effective_config(section, glob)
        cfg["loras"] = _lora_entries_from_section(section)
        context = 0
        try:
            context = int(cfg.get("c") or router_item.get("context_length") or 0)
        except Exception:
            context = 0
        model_path = section.get("model", "")
        directory = str(Path(model_path).parent) if model_path else ""
        if directory and directory not in sizes:
            sizes[directory] = _model_disk_size(model_path)
        size = sizes.get(directory, 0)
        if not size:
            meta = router_item.get("meta") if isinstance(router_item, dict) else None
            if isinstance(meta, dict):
                size = int(meta.get("size") or 0)
        models.append({
            "id": name,
            "label": _model_label(name),
            "status": status,
            "error": error,
            "context": context,
            "config": cfg,
            "size_bytes": size,
            "managed": name in managed,
            "path": model_path,
            "mmproj": section.get("mmproj", ""),
        })

    api_url = (PUBLIC_URL + "/v1") if PUBLIC_URL else "/v1"
    return {
        "engine_ok": engine_ok,
        "lab": LAB_MODE,
        "active_engine": active_engine,
        "engines": _docker_engine_status() if view in ("all", "engines") else {},
        "strata_models": strata_models,
        "gpu": _gpu_info(),
        "models": models,
        "operation": _operation_snapshot(),
        "downloads": _downloads_snapshot(),
        "keys": _keys_snapshot() if view in ("all", "keys") else [],
        "usage": USAGE.snapshot() if view in ("all", "keys") else None,
        "loras": _loras_snapshot(models) if view in ("all", "models", "lora") else [],
        "lora_jobs": _lora_jobs_snapshot(),
        "api_url": api_url,
        "chat_url": os.environ.get("PANEL_CHAT_URL", ""),
        "now": int(time.time()),
    }


def _model_exists(name: str) -> bool:
    return name in _sections_map()


def _validate_model_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not MODEL_NAME_RE.match(name):
        raise HTTPException(400, "Имя модели: латинские буквы, цифры, точка и дефис (2–63 символа). Регистр не важен.")
    return name


def _start_model_op(name: str, kind: str, message: str, func) -> dict:
    if not _model_exists(name):
        raise HTTPException(404, "Модель не найдена в models.ini")
    op = _start_operation(kind, name, message, func)
    if op is None:
        raise HTTPException(409, "Другая операция ещё выполняется — дождись её окончания.")
    return {"ok": True, "operation": op}


@app.post("/api/models/{name}/load")
def api_model_load(name: str, _: None = Depends(require_admin)) -> dict[str, Any]:
    _require_llamacpp()
    if name not in _sections_map():
        raise HTTPException(404, "Модель не найдена в models.ini")
    return _start_model_op(name, "load", f"Загружаю {_model_label(name)}…", lambda: (_load_model(name), f"Модель {name} загружена")[1])


@app.post("/api/models/{name}/unload")
def api_model_unload(name: str, _: None = Depends(require_admin)) -> dict[str, Any]:
    _require_llamacpp()
    if name not in _sections_map():
        raise HTTPException(404, "Модель не найдена в models.ini")
    return _start_model_op(name, "unload", f"Выгружаю {_model_label(name)}…", lambda: (_unload_model(name), f"Модель {name} выгружена")[1])


@app.post("/api/models/{name}/config")
def api_model_config(name: str, payload: dict, _: None = Depends(require_admin)) -> dict[str, Any]:
    _require_llamacpp()
    if name not in _sections_map():
        raise HTTPException(404, "Модель не найдена в models.ini")
    sections = _sections_map()
    glob = sections.get("*", {})
    current = _effective_config(sections[name], glob)

    def pick(key: str, fallback: str) -> str:
        value = payload.get(key, current.get(key, fallback))
        return str(value).strip() if value is not None else ""

    try:
        ctx = int(pick("c", "32768"))
    except ValueError:
        raise HTTPException(400, "Контекст должен быть целым числом.")
    if ctx < 512 or ctx > 16_777_216:
        raise HTTPException(400, "Контекст: от 512 до 16 777 216 токенов.")
    ngl_raw = pick("n-gpu-layers", "")
    moe_raw = pick("n-cpu-moe", "")
    try:
        ngl = int(ngl_raw) if ngl_raw != "" else None
    except ValueError:
        raise HTTPException(400, "Слоёв на GPU: целое число или пусто (авто).")
    if ngl is not None and (ngl < -2 or ngl > 999):
        raise HTTPException(400, "Слоёв на GPU: от -2 до 999 или пусто (авто).")
    try:
        moe = int(moe_raw) if moe_raw != "" else None
    except ValueError:
        raise HTTPException(400, "MoE-слоёв на CPU: целое число или пусто.")
    if moe is not None and (moe < 0 or moe > 999):
        raise HTTPException(400, "MoE-слоёв на CPU: от 0 до 999 или пусто.")
    try:
        parallel = int(pick("parallel", "1"))
    except ValueError:
        raise HTTPException(400, "Параллельных слотов: целое число.")
    if parallel < 1 or parallel > 64:
        raise HTTPException(400, "Параллельных слотов: от 1 до 64.")
    kv_k = pick("cache-type-k", "f16")
    kv_v = pick("cache-type-v", "f16")
    if kv_k not in KV_TYPES or kv_v not in KV_TYPES:
        raise HTTPException(400, "KV-кэш: недопустимый тип.")
    flash = pick("flash-attn", "auto")
    if flash not in FLASH_VALUES:
        raise HTTPException(400, "Flash attention: auto, on или off.")
    kv_unified = pick("kv-unified", "auto")
    if kv_unified not in ("auto", "true", "false"):
        raise HTTPException(400, "Единый KV-кэш: auto, true или false.")

    updates: dict[str, Optional[str]] = {
        "c": str(ctx),
        "n-gpu-layers": str(ngl) if ngl is not None else "",
        "n-cpu-moe": str(moe) if moe is not None else "",
        "cache-type-k": kv_k,
        "cache-type-v": kv_v,
        "flash-attn": flash,
        "parallel": str(parallel),
        "kv-unified": kv_unified if kv_unified in ("true", "false") else "",
    }

    if "loras" in payload:
        raw_loras = payload.get("loras") or []
        if not isinstance(raw_loras, list):
            raise HTTPException(400, "Поле loras должно быть списком.")
        chosen: list[tuple[str, float]] = []
        seen: set[str] = set()
        for item in raw_loras:
            if not isinstance(item, dict):
                raise HTTPException(400, "Неверный формат LoRA.")
            file = str(item.get("file") or "").strip()
            if not file or "/" in file or "\\" in file or ".." in file:
                raise HTTPException(400, "Недопустимое имя файла LoRA.")
            if not (LORA_DIR / file).is_file():
                raise HTTPException(400, f"Файл LoRA {file} не найден на диске.")
            try:
                scale = float(item.get("scale", 1.0))
            except Exception:
                raise HTTPException(400, f"Сила LoRA {file}: нужно число.")
            if not (0.0 <= scale <= 5.0):
                raise HTTPException(400, f"Сила LoRA {file}: от 0 до 5.")
            if file not in seen:
                chosen.append((file, scale))
                seen.add(file)
        updates["lora"] = ""
        updates["lora-scaled"] = ",".join(
            f"/models/loras/{file}:{scale:g}" for file, scale in chosen
        )

    def apply() -> str:
        _backup_ini()
        text = _read_ini()
        text = _set_section_keys(text, name, updates)
        _write_ini_text(text)
        _restart_llm()
        return "Настройки применены, движок перезапущен"

    return _start_model_op(name, "config", f"Применяю настройки {_model_label(name)} и перезапускаю движок…", apply)


@app.post("/api/models/{name}/delete")
def api_model_delete(name: str, _: None = Depends(require_admin)) -> dict[str, Any]:
    _require_llamacpp()
    if name not in _sections_map():
        raise HTTPException(404, "Модель не найдена в models.ini")
    sections = _sections_map()
    target_dir = (MODELS_LLM_DIR / name).resolve()
    if any(other != name and cfg.get("model") and
           Path(cfg["model"]).resolve().is_relative_to(target_dir)
           for other, cfg in sections.items()):
        raise HTTPException(409, "Файлы используются другим режимом. Удаление отменено.")
    if name not in _managed_names():
        raise HTTPException(400, "Эту модель нельзя удалить: она встроенная.")

    def delete_model() -> str:
        _backup_ini()
        text = _read_ini()
        text = _remove_managed_section(text, name)
        _write_ini_text(text)
        target = (MODELS_LLM_DIR / name).resolve()
        llm_root = MODELS_LLM_DIR.resolve()
        if target.parent != llm_root:
            raise RuntimeError("Путь модели вне /models/llm — удаление отменено.")
        if target.exists():
            shutil.rmtree(target)
        _restart_llm()
        return f"Модель {name} удалена"

    return _start_model_op(name, "delete", f"Удаляю {_model_label(name)}…", delete_model)


@app.post("/api/operation/clear")
def api_operation_clear(_: None = Depends(require_admin)) -> dict[str, bool]:
    with OP_MUTEX:
        if _operation and _operation.get("status") == "running":
            raise HTTPException(409, "Операция ещё выполняется.")
        _operation.clear()
    return {"ok": True}


@app.post("/api/engines/switch")
def api_engine_switch(payload: dict, _: None = Depends(require_admin)) -> dict[str, Any]:
    target = str(payload.get("engine") or "").strip()
    if target not in ("llamacpp", "strata"):
        raise HTTPException(400, "Движок должен быть llamacpp или strata.")
    if _has_active_model_downloads():
        raise HTTPException(409, "Сначала дождись окончания скачивания модели — потом переключай движок.")
    title = "Strata" if target == "strata" else "llama.cpp"
    op = _start_operation(
        "engine", None, f"Переключаю движок на {title}…",
        lambda: _switch_engine_safe(target),
    )
    if op is None:
        raise HTTPException(409, "Другая операция ещё выполняется — дождись её окончания.")
    return {"ok": True, "operation": op}


# ---- HF endpoints -----------------------------------------------------------
@app.get("/api/hf/search")
def api_hf_search(q: str = "", sort: str = "downloads", min_downloads: int = 0,
                  fit_only: bool = False, vision_only: bool = False,
                  _: None = Depends(require_admin)) -> dict[str, Any]:
    query = (q or "").strip()
    if not query:
        raise HTTPException(400, "Пустой запрос.")
    sort = sort if sort in ("downloads", "date", "name") else "downloads"
    min_downloads = max(0, int(min_downloads or 0))
    repo = _normalize_repo(query)
    results: list[dict[str, Any]] = []
    if repo:
        try:
            info = _hf_get(f"/api/models/{urllib.parse.quote(repo, safe='/')}", timeout=20).json()
            results = [{
                "id": repo,
                "downloads": info.get("downloads") or 0,
                "last_modified": str(info.get("lastModified") or "")[:10],
            }]
        except HTTPException:
            raise
        except Exception:
            results = [{"id": repo, "downloads": 0, "last_modified": ""}]
    else:
        sort_param = {
            "downloads": ("downloads", "-1"),
            "date": ("lastModified", "-1"),
            "name": ("downloads", "-1"),
        }[sort]
        limit = 40 if (fit_only or vision_only or min_downloads > 0) else 15
        if sort == "name":
            limit = max(limit, 60)
        encoded = urllib.parse.quote(query)
        data = _hf_get(
            f"/api/models?search={encoded}&filter=gguf&sort={sort_param[0]}&direction={sort_param[1]}&limit={limit}"
            "&expand[]=downloads&expand[]=lastModified", timeout=30
        ).json()
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict):
                results.append({
                    "id": item.get("id", ""),
                    "downloads": item.get("downloads") or 0,
                    "last_modified": str(item.get("lastModified") or "")[:10],
                })
    results = [item for item in results if int(item.get("downloads") or 0) >= min_downloads]
    if sort == "name":
        results.sort(key=lambda item: str(item.get("id") or "").lower())
    if fit_only or vision_only or repo:
        results = _enrich_search_results(results)
        if fit_only:
            results = [item for item in results if item.get("fit_possible")]
        if vision_only:
            results = [item for item in results if item.get("has_vision")]
    if sort == "name":
        results.sort(key=lambda item: str(item.get("id") or "").lower())
    return {"results": results[:25]}


@app.get("/api/hf/files")
def api_hf_files(repo: str = "", _: None = Depends(require_admin)) -> dict[str, Any]:
    repo = _normalize_repo(repo) or (repo or "").strip()
    if not repo or "/" not in repo:
        raise HTTPException(400, "Укажи репозиторий вида owner/repo.")
    quants, mmprojs = _repo_groups(repo)
    gpu = _gpu_info()
    return {
        "cache": _hf_cache_estimate(repo) if quants else None,
        "repo": repo,
        "quants": [{
            "quant": g["quant"],
            "size": g["size"],
            "parts": g["parts"],
            "fits": _fit_label(g["size"], gpu),
        } for g in quants],
        "mmprojs": [{
            "name": os.path.basename(f["path"]),
            "url": f["path"],
            "size": int(f.get("size") or 0),
        } for f in mmprojs],
    }


@app.post("/api/downloads")
def api_start_download(payload: dict, _: None = Depends(require_admin)) -> dict[str, Any]:
    _require_llamacpp()
    name = _validate_model_name(str(payload.get("name") or ""))
    repo = _normalize_repo(str(payload.get("repo") or ""))
    quant = str(payload.get("quant") or "").strip()
    try:
        ctx = int(payload.get("ctx") or 32768)
    except Exception:
        raise HTTPException(400, "Контекст должен быть целым числом.")
    if ctx < 512 or ctx > 16_777_216:
        raise HTTPException(400, "Контекст: от 512 до 16 777 216 токенов.")
    include_mmproj = bool(payload.get("mmproj"))
    if not repo:
        raise HTTPException(400, "Неверный репозиторий.")
    if not quant:
        raise HTTPException(400, "Не выбран квант.")
    if _model_exists(name):
        raise HTTPException(409, f"Модель {name} уже есть в models.ini.")
    with DL_LOCK:
        for job in DOWNLOADS.values():
            if job.get("status") not in ("done", "error"):
                raise HTTPException(409, "Уже идёт скачивание — дождись его окончания.")
    files, mmproj = _resolve_hf_files(repo, quant, include_mmproj)
    total = sum(int(f.get("size") or 0) for f in files) + (int(mmproj.get("size") or 0) if mmproj else 0)
    if total <= 0:
        raise HTTPException(400, "Не удалось определить размер файлов.")
    free = shutil.disk_usage(MODELS_ROOT).free
    if total + 20 * 10 ** 9 > free:
        raise HTTPException(409, f"Мало места на диске: нужно {total / 1e9:.1f} ГБ + запас 20 ГБ, свободно {free / 1e9:.1f} ГБ.")
    dest = (MODELS_LLM_DIR / name).resolve()
    if dest.parent != MODELS_LLM_DIR.resolve():
        raise HTTPException(400, "Недопустимый путь загрузки.")
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "name": name,
        "repo": repo,
        "quant": quant,
        "ctx": ctx,
        "files": files,
        "mmproj": mmproj,
        "dest": str(dest),
        "status": "queued",
        "total_bytes": total,
        "downloaded_bytes": 0,
        "error": None,
        "created_at": time.time(),
    }
    with DL_LOCK:
        DOWNLOADS[job_id] = job
    threading.Thread(target=_download_worker, args=(job_id,), daemon=True, name=f"dl-{name}").start()
    return {"ok": True, "id": job_id, "job": _job_public(job)}


# ---- LoRA endpoints ---------------------------------------------------------
@app.get("/api/loras/inspect")
def api_loras_inspect(repo: str = "", _: None = Depends(require_admin)) -> dict[str, Any]:
    normalized = _normalize_repo(repo) or (repo or "").strip()
    if not normalized or "/" not in normalized:
        raise HTTPException(400, "Укажи репозиторий Hugging Face вида owner/repo.")
    return _inspect_lora_repo(normalized)


@app.post("/api/loras/install")
def api_loras_install(payload: dict, _: None = Depends(require_admin)) -> dict[str, Any]:
    name = _validate_model_name(str(payload.get("name") or ""))
    repo = _normalize_repo(str(payload.get("repo") or ""))
    kind = str(payload.get("kind") or "")
    if not repo:
        raise HTTPException(400, "Неверный репозиторий.")
    if kind not in ("gguf", "peft"):
        raise HTTPException(400, "Тип LoRA должен быть gguf или peft.")
    out_file = f"{name}.gguf"
    with LORA_LOCK:
        if any(item.get("file") == out_file for item in LORAS) or (LORA_DIR / out_file).exists():
            raise HTTPException(409, f"LoRA с именем {name} уже есть.")
    with LORA_JOBS_LOCK:
        for job in LORA_JOBS.values():
            if job.get("status") not in ("done", "error"):
                raise HTTPException(409, "Уже идёт установка LoRA — дождись её окончания.")
    info = _inspect_lora_repo(repo)
    if kind == "gguf":
        file_path = str(payload.get("file") or "")
        meta = next((item for item in info["ggufs"] if item["path"] == file_path), None)
        if not meta:
            raise HTTPException(400, "Этот файл не найден в репозитории.")
        if not meta.get("size"):
            raise HTTPException(400, "Не удалось определить размер файла.")
        total = int(meta["size"])
        job_extra: dict[str, Any] = {"file": meta}
    else:
        directory = str(payload.get("dir") or "")
        peft = next((item for item in info["pefts"] if item["dir"] == directory), None)
        if not peft:
            raise HTTPException(400, "Адаптер не найден в репозитории.")
        if not peft.get("supported"):
            raise HTTPException(400, peft.get("reason") or "Адаптер не поддерживается.")
        files = peft.get("files") or []
        if not files:
            raise HTTPException(400, "Не удалось определить файлы адаптера.")
        total = sum(int(item.get("size") or 0) for item in files)
        base_model = str(payload.get("base_model") or peft.get("base_model") or "").strip() or None
        job_extra = {"files": files, "dir": directory, "base_model": base_model}
    if total <= 0:
        raise HTTPException(400, "Не удалось определить размер LoRA.")
    free = shutil.disk_usage(MODELS_ROOT).free
    if total + 2 * 10 ** 9 > free:
        raise HTTPException(409, "Мало места на диске для LoRA.")
    job_id = uuid.uuid4().hex[:12]
    job: dict[str, Any] = {
        "id": job_id,
        "name": name,
        "repo": repo,
        "kind": kind,
        "status": "queued",
        "total_bytes": total,
        "downloaded_bytes": 0,
        "error": None,
        "created_at": time.time(),
        **job_extra,
    }
    with LORA_JOBS_LOCK:
        LORA_JOBS[job_id] = job
    threading.Thread(target=_lora_worker, args=(job_id,), daemon=True, name=f"lora-{name}").start()
    return {"ok": True, "id": job_id, "job": _lora_job_public(job)}


@app.delete("/api/loras/{lora_id}")
def api_loras_delete(lora_id: str, _: None = Depends(require_admin)) -> dict[str, bool]:
    with LORA_LOCK:
        entry = next((item for item in LORAS if item.get("id") == lora_id), None)
    if not entry:
        raise HTTPException(404, "LoRA не найден.")
    file = str(entry.get("file") or "")
    usage = _lora_usage({file})
    if usage.get(file):
        raise HTTPException(409, "LoRA используется моделями: " + ", ".join(usage[file]) + ". Сначала отключи его в настройках модели.")
    try:
        (LORA_DIR / file).unlink(missing_ok=True)
    except Exception as exc:
        raise HTTPException(500, f"Не удалось удалить файл LoRA: {exc}")
    with LORA_LOCK:
        LORAS[:] = [item for item in LORAS if item.get("id") != lora_id]
        _save_loras_locked()
    return {"ok": True}


# ---- keys -------------------------------------------------------------------
def _limit(value) -> int:
    if type(value) is not int or not 0 <= value <= 10_000_000:
        raise HTTPException(400, "Укажи целое число от 0 до 10 000 000.")
    return value


@app.patch("/api/keys/{key_id}")
def api_key_limit(key_id: str, payload: dict, _: None = Depends(require_admin)):
    limit = _limit(payload.get("daily_limit"))
    with KEYS_LOCK:
        for entry in KEYS:
            if entry["id"] == key_id:
                previous = entry.get("daily_limit", 0)
                entry["daily_limit"] = limit
                try:
                    _save_keys_locked()
                except OSError:
                    entry["daily_limit"] = previous
                    raise
                return _public_key(entry)
    raise HTTPException(404, "Ключ не найден.")


@app.post("/api/keys")
def api_create_key(payload: dict, _: None = Depends(require_admin)) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Укажи название ключа.")
    if len(name) > 80:
        raise HTTPException(400, "Название слишком длинное.")
    token, entry = _create_key(name, _limit(payload.get("daily_limit", 0)))
    return {"key": token, "entry": entry}


@app.delete("/api/keys/{key_id}")
def api_delete_key(key_id: str, _: None = Depends(require_admin)) -> dict[str, bool]:
    if not _delete_key(key_id):
        raise HTTPException(404, "Ключ не найден.")
    return {"ok": True}


# ---- OpenAI-совместимый прокси /v1 -----------------------------------------
_http_client: Optional[httpx.AsyncClient] = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=None, write=120.0, pool=10.0), follow_redirects=False)
    return _http_client


def _bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


_FORWARD_SKIP_REQ = {
    "host", "authorization", "x-api-key", "content-length", "connection", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
}
_FORWARD_SKIP_RESP = {
    "content-length", "transfer-encoding", "connection", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer", "upgrade",
}


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def api_gateway(request: Request, path: str) -> Response:
    token = _bearer_token(request)
    entry = _find_key(token)
    if not entry:
        return Response(
            content=json.dumps({"error": {"message": "Invalid API key", "type": "authentication_error"}}),
            status_code=401, media_type="application/json",
        )
    if ACTIVE_ENGINE == "strata":
        upstream_url = f"{STRATA_URL}/v1/{path}"
        upstream_key = _strata_api_key()
    else:
        upstream_url = f"{LLM_URL}/v1/{path}"
        upstream_key = _router_api_key()
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        if key.lower() in _FORWARD_SKIP_REQ:
            continue
        headers[key] = value
    if upstream_key:
        headers["Authorization"] = "Bearer " + upstream_key
    headers["Accept-Encoding"] = "identity"
    client = _get_http_client()
    content = request.stream() if request.method not in ("GET", "HEAD") else None
    upstream_request = client.build_request(
        request.method, upstream_url, headers=headers, params=request.query_params, content=content,
    )
    counted = request.method == "POST"
    day, retry_after = day_window()
    if counted:
        try:
            ok = await asyncio.to_thread(USAGE.reserve, day, entry["id"], entry.get("daily_limit", 0))
        except sqlite3.Error:
            raise HTTPException(503, "Учёт запросов временно недоступен.")
        if not ok:
            return Response(status_code=429, media_type="application/json",
                            headers={"Retry-After": str(retry_after)},
                            content=json.dumps({"error": {"message": "Daily request limit reached",
                                                         "type": "rate_limit_exceeded"}}))

    def record(meter, failed):
        try:
            USAGE.finish(day, entry["id"], meter, failed)
        except sqlite3.Error:
            logging.exception("Cannot save usage counters")

    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.RequestError as exc:
        if counted:
            await asyncio.to_thread(record, Meter(), True)
        return Response(
            content=json.dumps({"error": {"message": f"engine unavailable: {exc}", "type": "server_error"}}),
            status_code=502, media_type="application/json",
        )
    response_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in _FORWARD_SKIP_RESP}

    async def relay():
        meter = Meter(upstream.headers.get("content-type", ""), upstream.headers.get("content-encoding", ""))
        failed = True
        try:
            async for chunk in upstream.aiter_raw():
                if counted:
                    meter.feed(chunk)
                yield chunk
            meter.end()
            failed = upstream.status_code >= 400
        finally:
            try:
                await upstream.aclose()
            finally:
                if counted:
                    await asyncio.shield(asyncio.to_thread(record, meter, failed))

    return StreamingResponse(relay(), status_code=upstream.status_code, headers=response_headers)


def _router_api_key() -> str:
    try:
        for line in API_KEY_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    except Exception:
        pass
    return ""


app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
