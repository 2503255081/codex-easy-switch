"""Validate optional OpenCodex native catalog before attaching it to Codex."""
from __future__ import annotations

import hashlib
import http.client
import copy
import json
import re
import subprocess
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .config import atomic_write
from .model_directory import VerifiedDirectory, read_models
from .probe import clean_env
from .profiles import Profile, data_dir
from .network import build_api_opener


def connection_error(exc: Exception) -> str:
    """Describe network failures without echoing URLs, response bodies or keys."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if code in (301, 302, 303, 307, 308):
            return f"服务返回 HTTP {code} 重定向，请填写最终 API 基础地址（通常以 /v1 结尾）；不会自动向跳转地址发送密钥。"
        if code in (401, 403):
            return f"服务返回 HTTP {code}，请检查完整 API 密钥、所属平台、计费类型及访问权限。"
        if code == 404:
            return "服务返回 HTTP 404，请检查中转站地址是否包含正确的 API 路径。"
        if code == 429:
            return "服务返回 HTTP 429，请检查调用频率或额度。"
        if code >= 500:
            return f"服务或公网链路返回 HTTP {code}，请检查中转站及其公网连接。"
        return f"服务返回 HTTP {code}，请检查地址和服务配置。"
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return "连接超时，请检查网络或中转站响应速度后重试。"
    if isinstance(reason, (http.client.IncompleteRead, ssl.SSLEOFError)):
        return "模型列表传输中断，请检查网络或代理后重试。"
    if isinstance(reason, socket.gaierror):
        return "域名解析失败，请检查网络和 DNS。"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "HTTPS 证书校验失败，请检查系统时间、域名与证书是否匹配，以及服务端证书链。Mac 使用系统钥匙串信任设置；企业代理需配置其可信证书。"
    if isinstance(reason, ssl.SSLError):
        return "HTTPS 证书或加密连接失败，请检查系统时间和证书。"
    if isinstance(reason, ConnectionRefusedError):
        return "连接被拒绝，请检查中转站服务是否运行。"
    if isinstance(reason, (ConnectionResetError, ConnectionAbortedError)):
        return "连接被中断，请检查网络或中转站服务。"
    return "网络连接失败，请检查网络、代理设置和中转站地址。"


def list_bailian_authorized(base_url: str, key: str, supported: tuple[str, ...]) -> list[str]:
    """Query Beijing workspace's documented inference permissions without inference."""
    parsed = urllib.parse.urlsplit(base_url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.port is not None or parsed.username or parsed.password
            or parsed.path.rstrip("/") != "/compatible-mode/v1"
            or not re.fullmatch(r"[a-z0-9-]+\.cn-beijing\.maas\.aliyuncs\.com", host)
            or host.startswith("token-plan.")):
        raise ValueError("查询授权需填写百炼北京地域业务空间 ID；其他地域请手动选择模型。")
    found = []
    allowed = set(supported)
    opener = build_api_opener()
    for page in range(1, 6):
        params = urllib.parse.urlencode({"authorization_scope": "AUTHORIZED", "action": "INFERENCE", "page_no": page, "page_size": 200})
        url = f"https://{host}/api/v1/models/permissions?{params}"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        try:
            with opener.open(req, timeout=20) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("模型授权列表过大。")
            doc = json.loads(raw)
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError("无法读取百炼模型授权：" + connection_error(exc)) from exc
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("百炼模型授权返回格式无效。") from exc
        if not isinstance(doc, dict) or doc.get("success") is not True or not isinstance(doc.get("output"), dict):
            raise ValueError("百炼模型授权查询失败或返回格式无效。")
        output = doc["output"]
        entries = output.get("permissions")
        if not isinstance(entries, list) or len(entries) > 200:
            raise ValueError("百炼模型授权列表格式无效。")
        for item in entries:
            if not isinstance(item, dict): continue
            name = item.get("model")
            permissions = item.get("permissions")
            if isinstance(name, str) and name in allowed and isinstance(permissions, dict) and permissions.get("inference") is True and name not in found:
                found.append(name)
        total = output.get("total")
        if not entries or len(entries) < 200 or (isinstance(total, int) and page * 200 >= total): break
    return found


def deepseek_catalog() -> tuple[Path, list[dict]]:
    """Build from the installed Codex cache; the caller validates with its CLI."""
    import os
    home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    try:
        cached = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        models = cached.get("models")
        template = next(m for m in models if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug"))
    except (OSError, ValueError, TypeError, StopIteration) as exc:
        raise RuntimeError("找不到可用的 Codex 原生模型目录。请先用个人账号正常启动一次 Codex 后重试。") from exc
    model = copy.deepcopy(template)
    model.update(slug="deepseek-flash", display_name="DeepSeek Flash", description="DeepSeek 官方原生 Responses API",
                 visibility="list", priority=0, default_reasoning_level="low", context_window=1048576,
                 max_context_window=1048576, input_modalities=["text", "image"], additional_speed_tiers=[],
                 service_tiers=[], availability_nux=None, upgrade=None, prefer_websockets=False,
                 apply_patch_tool_type="freeform", supports_parallel_tool_calls=True,
                 tool_mode=None, use_responses_lite=False, experimental_supported_tools=[],
                 supports_image_detail_original=True, auto_compact_token_limit=None)
    model["supported_reasoning_levels"] = [{"effort": e, "description": e} for e in ("none", "low", "high", "max")]
    pro = copy.deepcopy(model)
    pro.update(slug="deepseek-v4-pro", display_name="DeepSeek V4 Pro", priority=1,
               input_modalities=["text"], supports_image_detail_original=False)
    models = [model, pro]
    raw = json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path = data_dir() / "catalogs" / ("catalog-" + hashlib.sha256(raw).hexdigest() + ".json")
    if path.exists() and path.read_bytes() != raw:
        raise RuntimeError("模型目录文件不匹配。")
    if not path.exists():
        atomic_write(path, raw)
    return path, models


def reasoning_levels(provider: str, model: str) -> tuple[str, ...]:
    """Only advertise distinct efforts documented for the specific service/model."""
    if provider in ("qwen", "qianwen"):
        if model in ("qwen3.8-max", "qwen3.8-flash"):
            return ("none", "low", "medium", "xhigh")
        if model in ("deepseek-v4-flash-0731", "deepseek-v4-pro-0813", "deepseek-v4.1-flash"):
            return ("none", "low", "high", "max")
        if model == "glm-5.3":
            return ("low", "high", "max")
        if model in ("glm-5.2", "deepseek-v4-pro"):
            return ("none", "high", "max")
    if provider == "doubao" and model in (
        "doubao-seed-evolving", "doubao-seed-2-1-pro-260915", "doubao-seed-2-1-lite-260915",
        "doubao-seed-2-1-pro-260628", "doubao-seed-2-1-turbo-260628",
        "doubao-seed-2-0-lite-260428", "doubao-seed-2-0-mini-260428",
    ):
        return ("minimal", "low", "medium", "high")
    return ("low",)


def fixed_catalog(model_id: str, provider_name: str, model_ids: list[str] | None = None, provider: str = "") -> tuple[Path, list[dict]]:
    """Use the installed Codex schema for one explicitly configured model."""
    import os
    home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
    try:
        cached = json.loads((home / "models_cache.json").read_text(encoding="utf-8"))
        template = next(m for m in cached.get("models", []) if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug"))
    except (OSError, ValueError, TypeError, StopIteration) as exc:
        raise RuntimeError("找不到 Codex 模型模板，请先用个人账号启动一次 Codex。") from exc
    model = copy.deepcopy(template)
    model.update(slug=model_id, display_name=model_id, description=provider_name + " Responses API",
                 visibility="list", priority=0, default_reasoning_level="low",
                 context_window=32768, max_context_window=32768, input_modalities=["text"],
                 additional_speed_tiers=[], service_tiers=[], availability_nux=None, upgrade=None,
                 prefer_websockets=False, apply_patch_tool_type="freeform", supports_parallel_tool_calls=False,
                 tool_mode=None, use_responses_lite=False, experimental_supported_tools=[],
                 supports_image_detail_original=False, auto_compact_token_limit=None)
    model["supported_reasoning_levels"] = [{"effort": "low", "description": "low"}]
    ids = list(dict.fromkeys([model_id, *(model_ids or [])]))
    if len(ids) > 100 or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", value) for value in ids):
        raise ValueError("模型列表无效。")
    models = []
    for priority, value in enumerate(ids):
        item = copy.deepcopy(model)
        levels = reasoning_levels(provider, value)
        default = "low" if "low" in levels else ("high" if "high" in levels else levels[0])
        item.update(slug=value, display_name=value, priority=priority, default_reasoning_level=default,
                    supported_reasoning_levels=[{"effort": e, "description": e} for e in levels])
        models.append(item)
    raw = json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path = data_dir() / "catalogs" / ("catalog-" + hashlib.sha256(raw).hexdigest() + ".json")
    if path.exists() and path.read_bytes() != raw:
        raise RuntimeError("模型目录文件不匹配。")
    if not path.exists():
        atomic_write(path, raw)
    return path, models


def test_responses(profile: Profile, key: str) -> None:
    """Send a short user-initiated inference; this can consume paid quota."""
    payload = json.dumps({"model": profile.model, "input": "Reply with OK.", "max_output_tokens": 32, "stream": False}).encode("utf-8")
    request = urllib.request.Request(profile.base_url + "/responses", data=payload, method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with build_api_opener().open(request, timeout=45) as response:
            raw = response.read(1024 * 1024 + 1)
        document = json.loads(raw)
        if len(raw) > 1024 * 1024 or not isinstance(document, dict) or not isinstance(document.get("output"), list):
            raise ValueError("服务没有返回有效的 Responses 数据。")
        if document.get("status") in ("failed", "incomplete"):
            raise ValueError("服务返回失败或未完成的推理结果。")
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError("模型调用失败：" + connection_error(exc)) from exc
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("服务返回的数据不是有效的 Responses JSON。") from exc


@dataclass
class ModelDirectory:
    candidates: list[tuple[str, dict]]
    native_models: list[dict] | None = None
    cache: VerifiedDirectory | None = None
    cached: bool = False

    def save_verified(self) -> None:
        if self.cached or not self.cache:
            return
        if self.native_models:
            self.cache.save(self.native_models)
        else:
            self.cache.discard()


def load_directory(profile: Profile, key: str, cli: Path | None, *, opencodex_header: bool = True,
                   for_launch: bool = False) -> ModelDirectory:
    """Keep hidden native entries alongside the selectable subset from a single GET."""
    url = profile.base_url + "/models"
    cache = None
    if opencodex_header:
        version = subprocess.run([str(cli), "--version"], capture_output=True, text=True, timeout=10,
                                 env=clean_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        match = re.match(r"^codex-cli\s+(\S+)", version.stdout.strip())
        if version.returncode or not match:
            raise RuntimeError("无法读取 Codex 版本，未更改配置。")
        url += "?" + urllib.parse.urlencode({"client_version": match.group(1)})
        if for_launch:
            cache = VerifiedDirectory(profile, key, match.group(1))
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    if opencodex_header:
        headers["x-opencodex-api-key"] = key
    try:
        document, cached = read_models(url, headers, cache)
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError("无法读取模型列表：" + connection_error(exc) + " 配置未修改。") from exc
    except ValueError as exc:
        raise RuntimeError("模型列表格式无效或过大，配置未修改。") from exc
    if not isinstance(document, dict):
        raise ValueError("中转站返回的模型列表格式不受支持。")
    native = isinstance(document.get("models"), list) and bool(document["models"])
    items = document["models"] if native else document.get("data")
    if not isinstance(items, list) or len(items) > 1000:
        raise ValueError("中转站没有返回可用的模型列表，配置未修改。")
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("slug") if native else item.get("id")
        visible = item.get("visibility") == "list" if native else not item.get("hidden", False)
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", name) and visible:
            candidates.append((name, item))
    ids = {name for name, _ in candidates}
    candidates = [(name, item) for name, item in candidates if not (name.endswith("--fast") and name[:-6] in ids)]
    if not candidates:
        raise ValueError("中转站没有可用的可见模型，配置未修改。")
    return ModelDirectory(candidates, items if native else None, cache, cached)


def list_models(profile: Profile, key: str, cli: Path | None, opencodex_header: bool = True) -> tuple[list[tuple[str, dict]], bool]:
    """Settings connection tests always require a live response."""
    directory = load_directory(profile, key, cli, opencodex_header=opencodex_header)
    return directory.candidates, bool(directory.native_models)


def discover(profile: Profile, key: str, cli: Path, preferred: str = "") -> tuple[str, bool]:
    candidates, native = list_models(profile, key, cli)
    if preferred and any(name == preferred for name, _ in candidates):
        return preferred, native
    for name, item in candidates:
        if item.get("is_default") is True or item.get("isDefault") is True:
            return name, native
    return candidates[0][0], native


def native_catalog(profile: Profile, models: list[dict], *, prefer_selected: bool = False) -> tuple[Path, list[dict]]:
    if not isinstance(models, list) or not 0 < len(models) <= 1000:
        raise ValueError("服务没有返回有效的 Codex 模型目录。")
    entries = {}
    for model in models:
        if not isinstance(model, dict) or not isinstance(model.get("slug"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", model["slug"]):
            raise ValueError("模型目录中存在无效的模型 ID。")
        if model.get("visibility") not in ("list", "hide") or model["slug"] in entries:
            raise ValueError("模型目录包含无效的可见性或重复模型。")
        entries[model["slug"]] = model
    models = [m for m in models if not (m["slug"].endswith("--fast") and m["slug"][:-6] in entries and entries[m["slug"][:-6]]["visibility"] == "list")]
    if profile.model not in [m["slug"] for m in models if m["visibility"] == "list"]:
        raise ValueError("所选模型未在服务的可见模型目录中启用。")
    if prefer_selected:
        # Desktop uses the first visible model by priority for model/list's
        # isDefault flag, independently of the model in config.toml.
        first_priority = min(m["priority"] for m in models if m["visibility"] == "list")
        # Preserve the server's priorities in the verified cache.
        models = [dict(m, priority=first_priority - 1) if m["slug"] == profile.model else m for m in models]
    raw = json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path = data_dir() / "catalogs" / ("catalog-" + hashlib.sha256(raw).hexdigest() + ".json")
    if path.exists() and path.read_bytes() != raw:
        raise RuntimeError("模型目录文件不匹配。")
    if not path.exists():
        atomic_write(path, raw)
    return path, models


def verify(models: list[dict], results: dict) -> None:
    data = results[3]["data"]
    actual = {item["id"]: not item.get("hidden", False) for item in data}
    expected = {model["slug"]: model["visibility"] == "list" for model in models}
    if actual != expected:
        raise ValueError("Codex 读取的模型列表与服务端目录不一致，配置未更改。")
    by_id = {item["id"]: item for item in data}
    for model in models:
        if model["visibility"] != "list":
            continue
        advertised = "fast" in (model.get("additional_speed_tiers") or []) or any(
            isinstance(t, dict) and (t.get("id") in ("fast", "priority") or str(t.get("name", "")).lower() == "fast")
            for t in (model.get("service_tiers") or []))
        entry = by_id[model["slug"]]
        selectable = any(isinstance(t, dict) and (t.get("id") in ("fast", "priority") or str(t.get("name", "")).lower() == "fast")
                         for t in (entry.get("serviceTiers") or []))
        if advertised and not selectable:
            raise ValueError("中转站声明了 Fast，但当前 Codex 未识别为可选择的速度档位：" + model["slug"])
