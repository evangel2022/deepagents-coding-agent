"""Persistent model profiles and Windows credential-backed API keys.

The normal configuration file contains only non-secret fields and a credential
reference.  On Windows the secret is stored in the user's Credential Manager;
there is no plaintext fallback.
"""

from __future__ import annotations

import ctypes
import json
import os
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

from dca.errors import DcaError
from dca.events.redact import redact_text

SUPPORTED_PROVIDERS = ("openai", "openai-compatible", "deepseek")
DEFAULT_PROFILE = "default"

DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"
PROVIDER_LABELS: dict[str, str] = {
    "openai": "OpenAI",
    "openai-compatible": "OpenAI-compatible",
    "deepseek": "DeepSeek",
}
PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "deepseek": DEEPSEEK_DEFAULT_BASE_URL,
}
PROVIDER_DEFAULT_MODELS: dict[str, str] = {
    "deepseek": DEEPSEEK_DEFAULT_MODEL,
}
PROVIDER_ENV_KEYS: dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openai-compatible": "",
}


class ModelConfigError(DcaError):
    error_type = "model_config_error"


class CredentialStoreError(ModelConfigError):
    error_type = "credential_store_error"


class UnsupportedProviderError(ModelConfigError):
    error_type = "unsupported_provider"


def effective_base_url(profile: ModelProfile) -> str:
    return profile.base_url or PROVIDER_DEFAULT_BASE_URLS.get(profile.provider, "")


def provider_env_key(provider: str) -> str:
    return PROVIDER_ENV_KEYS.get(provider, "")


def provider_env_api_key(provider: str) -> str | None:
    name = provider_env_key(provider)
    if not name:
        return None
    value = os.environ.get(name, "").strip()
    return value or None


@dataclass(frozen=True)
class ModelProfile:
    name: str
    provider: str = "openai"
    model_name: str = ""
    base_url: str = ""
    temperature: float | None = None
    max_output_tokens: int | None = None
    timeout_s: float = 120.0
    credential_ref: str = ""

    def validate(self) -> None:
        _validate_profile_name(self.name)
        if self.provider not in SUPPORTED_PROVIDERS:
            raise UnsupportedProviderError(
                f"不支持的 provider: {self.provider}; 支持 {', '.join(SUPPORTED_PROVIDERS)}"
            )
        if not self.model_name.strip():
            raise ModelConfigError("model_name 不能为空", error_type="invalid_model")
        if not _valid_model_id(self.model_name):
            raise ModelConfigError("model_name 不能包含换行或 NUL", error_type="invalid_model")
        if self.base_url:
            _validate_base_url(self.base_url)
        if self.provider == "openai-compatible" and not self.base_url:
            raise ModelConfigError(
                "openai-compatible 需要显式 base_url", error_type="missing_base_url"
            )
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ModelConfigError("temperature 必须在 0..2", error_type="invalid_temperature")
        if self.max_output_tokens is not None and not 1 <= self.max_output_tokens <= 1_000_000:
            raise ModelConfigError(
                "max_output_tokens 必须在 1..1000000", error_type="invalid_max_tokens"
            )
        if (
            self.provider == "deepseek"
            and self.max_output_tokens is not None
            and self.max_output_tokens > 393_216
        ):
            raise ModelConfigError(
                "DeepSeek max_output_tokens 上限为 393216", error_type="invalid_max_tokens"
            )
        if not 0 < self.timeout_s <= 1800:
            raise ModelConfigError("timeout_s 必须在 0..1800", error_type="invalid_timeout")

    def public(self, *, has_api_key: bool = False) -> dict[str, Any]:
        return {
            "name": self.name,
            "provider": self.provider,
            "model_name": self.model_name,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "timeout_s": self.timeout_s,
            "credential_ref": self.credential_ref,
            "has_api_key": has_api_key,
        }


@dataclass(frozen=True)
class ModelConfig:
    active_profile: str = ""
    profiles: dict[str, ModelProfile] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "active_profile": self.active_profile,
            "profiles": {name: profile.public() for name, profile in sorted(self.profiles.items())},
        }


class CredentialStore(Protocol):
    backend: str

    def get(self, ref: str) -> str | None: ...

    def set(self, ref: str, secret: str) -> None: ...

    def delete(self, ref: str) -> bool: ...


class MemoryCredentialStore:
    """Test double; never used as a silent production fallback."""

    backend = "memory"

    def __init__(self) -> None:
        self._values: dict[str, str] = {}

    def get(self, ref: str) -> str | None:
        return self._values.get(ref)

    def set(self, ref: str, secret: str) -> None:
        self._values[ref] = secret

    def delete(self, ref: str) -> bool:
        return self._values.pop(ref, None) is not None


class UnavailableCredentialStore:
    backend = "unavailable"

    def _fail(self) -> None:
        raise CredentialStoreError(
            "没有可用的 OS 凭据后端；拒绝回退为明文存储",
            error_type="credential_backend_unavailable",
        )

    def get(self, ref: str) -> str | None:
        del ref
        self._fail()
        return None

    def set(self, ref: str, secret: str) -> None:
        del ref, secret
        self._fail()

    def delete(self, ref: str) -> bool:
        del ref
        self._fail()
        return False


if os.name == "nt":
    _ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _CRED_TYPE_GENERIC = 1
    _CRED_PERSIST_LOCAL_MACHINE = 2
    _ERROR_NOT_FOUND = 1168

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_uint32),
            ("Type", ctypes.c_uint32),
            ("TargetName", ctypes.c_wchar_p),
            ("Comment", ctypes.c_wchar_p),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", ctypes.c_uint32),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", ctypes.c_uint32),
            ("AttributeCount", ctypes.c_uint32),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", ctypes.c_wchar_p),
            ("UserName", ctypes.c_wchar_p),
        ]

    _ADVAPI32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), ctypes.c_uint32]
    _ADVAPI32.CredWriteW.restype = ctypes.c_bool
    _ADVAPI32.CredReadW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    _ADVAPI32.CredReadW.restype = ctypes.c_bool
    _ADVAPI32.CredDeleteW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    _ADVAPI32.CredDeleteW.restype = ctypes.c_bool
    _ADVAPI32.CredFree.argtypes = [ctypes.c_void_p]

    class WindowsCredentialStore:
        """Windows Credential Manager backend using CredWrite/CredRead."""

        backend = "windows-credential-manager"

        def _target(self, ref: str) -> str:
            if not ref or any(ch in ref for ch in "\x00\r\n"):
                raise CredentialStoreError("非法 credential reference", error_type="invalid_ref")
            return f"DCA/model/{ref}"

        def get(self, ref: str) -> str | None:
            target = self._target(ref)
            pointer = ctypes.POINTER(_CREDENTIALW)()
            ok = _ADVAPI32.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer))
            if not ok:
                error = ctypes.get_last_error()
                if error == _ERROR_NOT_FOUND:
                    return None
                raise CredentialStoreError(
                    f"读取 Windows 凭据失败 (win32={error})",
                    error_type="credential_read_failed",
                )
            try:
                credential = pointer.contents
                size = int(credential.CredentialBlobSize)
                if not credential.CredentialBlob or size <= 0:
                    return ""
                data = ctypes.string_at(credential.CredentialBlob, size)
                return data.decode("utf-8", errors="strict")
            finally:
                _ADVAPI32.CredFree(pointer)

        def set(self, ref: str, secret: str) -> None:
            target = self._target(ref)
            data = secret.encode("utf-8")
            blob = (ctypes.c_ubyte * max(1, len(data)))()
            ctypes.memmove(blob, data, len(data))
            credential = _CREDENTIALW(
                Flags=0,
                Type=_CRED_TYPE_GENERIC,
                TargetName=target,
                Comment="DCA model API key",
                LastWritten=_FILETIME(0, 0),
                CredentialBlobSize=len(data),
                CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte)),
                Persist=_CRED_PERSIST_LOCAL_MACHINE,
                AttributeCount=0,
                Attributes=None,
                TargetAlias=None,
                UserName="dca",
            )
            if not _ADVAPI32.CredWriteW(ctypes.byref(credential), 0):
                error = ctypes.get_last_error()
                raise CredentialStoreError(
                    f"写入 Windows 凭据失败 (win32={error})",
                    error_type="credential_write_failed",
                )

        def delete(self, ref: str) -> bool:
            target = self._target(ref)
            ok = _ADVAPI32.CredDeleteW(target, _CRED_TYPE_GENERIC, 0)
            if ok:
                return True
            error = ctypes.get_last_error()
            if error == _ERROR_NOT_FOUND:
                return False
            raise CredentialStoreError(
                f"删除 Windows 凭据失败 (win32={error})",
                error_type="credential_delete_failed",
            )


def create_credential_store() -> CredentialStore:
    if os.name == "nt":
        return WindowsCredentialStore()
    return UnavailableCredentialStore()


def default_config_path() -> Path:
    override = os.environ.get("DCA_CONFIG_HOME")
    if override:
        return Path(override).expanduser() / "config.json"
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "dca" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "dca" / "config.json"
    return Path.home() / ".config" / "dca" / "config.json"


def workspace_config_path(workspace_root: str | Path) -> Path:
    """Workspace-local TUI model config.

    This is the default for the TUI because restricted Windows/DSH workspaces may
    deny the user AppData directory.  The file contains no API key, and the key
    remains in Windows Credential Manager.
    """

    override = os.environ.get("DCA_CONFIG_HOME")
    if override:
        return Path(override).expanduser() / "config.json"
    return Path(workspace_root).resolve() / ".dca" / "model-config.json"


class ModelConfigStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_config_path()

    def load(self) -> ModelConfig:
        if not self.path.exists():
            return ModelConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ModelConfigError(
                f"无法读取配置 {self.path}: {exc}; 可删除该文件重建或恢复备份",
                error_type="config_corrupt",
            ) from exc
        if not isinstance(raw, dict):
            raise ModelConfigError("配置根必须是对象", error_type="config_corrupt")
        active = raw.get("active_profile", "")
        if not isinstance(active, str):
            raise ModelConfigError("active_profile 必须是字符串", error_type="config_corrupt")
        profiles_raw = raw.get("profiles", {})
        if not isinstance(profiles_raw, dict):
            raise ModelConfigError("profiles 必须是对象", error_type="config_corrupt")
        profiles: dict[str, ModelProfile] = {}
        for name, item in profiles_raw.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                raise ModelConfigError("profile 条目非法", error_type="config_corrupt")
            if "api_key" in item or "key" in item:
                raise ModelConfigError(
                    f"profile {name!r} 含疑似明文 API key；拒绝读取。"
                    "请先备份文件，手动删除该字段，再通过 /settings 重新录入密钥。",
                    error_type="legacy_plaintext_secret",
                )
            try:
                profile = ModelProfile(
                    name=name,
                    provider=str(item.get("provider", "openai")),
                    model_name=str(item.get("model_name", "")),
                    base_url=str(item.get("base_url", "")),
                    temperature=_optional_float(item.get("temperature")),
                    max_output_tokens=_optional_int(item.get("max_output_tokens")),
                    timeout_s=float(item.get("timeout_s", 120.0)),
                    credential_ref=str(item.get("credential_ref", "")),
                )
                profile.validate()
            except (TypeError, ValueError, ModelConfigError) as exc:
                raise ModelConfigError(
                    f"profile {name!r} 非法: {exc}", error_type="config_corrupt"
                ) from exc
            profiles[name] = profile
        if active and active not in profiles:
            raise ModelConfigError(f"active_profile {active!r} 不存在", error_type="config_corrupt")
        return ModelConfig(active_profile=active, profiles=profiles)

    def save(self, config: ModelConfig) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ModelConfigError(
                f"无法创建配置目录 {self.path.parent}: {exc}. "
                "当前进程没有该目录写权限；请退出受限沙箱、切换完整权限，"
                "或设置 DCA_CONFIG_HOME 指向可写目录。已拒绝写入，未回退到明文。",
                error_type="config_write_failed",
            ) from exc
        payload = {
            "version": 1,
            "active_profile": config.active_profile,
            "profiles": {
                name: {
                    "provider": profile.provider,
                    "model_name": profile.model_name,
                    "base_url": profile.base_url,
                    "temperature": profile.temperature,
                    "max_output_tokens": profile.max_output_tokens,
                    "timeout_s": profile.timeout_s,
                    "credential_ref": profile.credential_ref,
                }
                for name, profile in config.profiles.items()
            },
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=".dca-config-", suffix=".tmp", dir=self.path.parent
            )
        except OSError as exc:
            raise ModelConfigError(
                f"无法创建配置文件临时文件: {exc}. 已拒绝写入，未回退到明文。",
                error_type="config_write_failed",
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except OSError as exc:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise ModelConfigError(
                f"无法写入配置文件 {self.path}: {exc}. 旧配置保持不变，未回退到明文。",
                error_type="config_write_failed",
            ) from exc
        except Exception:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise


@dataclass(frozen=True)
class ResolvedModel:
    profile: ModelProfile
    api_key: str

    def public(self) -> dict[str, Any]:
        return self.profile.public(has_api_key=bool(self.api_key))


class ModelConfigService:
    def __init__(
        self,
        store: ModelConfigStore | None = None,
        credentials: CredentialStore | None = None,
        *,
        model_factory: Callable[[ResolvedModel], Any] | None = None,
    ) -> None:
        self.store = store or ModelConfigStore()
        self.credentials = credentials or create_credential_store()
        self._model_factory = model_factory or build_chat_model

    def load(self) -> ModelConfig:
        return self.store.load()

    def snapshot(self) -> dict[str, Any]:
        config = self.load()
        profiles: dict[str, Any] = {}
        for name, profile in config.profiles.items():
            has_key = self._has_effective_key(profile)
            profiles[name] = profile.public(has_api_key=has_key)
        return {
            "config_path": str(self.store.path),
            "credential_backend": self.credentials.backend,
            "active_profile": config.active_profile,
            "profiles": profiles,
        }

    def get_profile(self, name: str) -> ModelProfile:
        config = self.load()
        profile = config.profiles.get(name)
        if profile is None:
            raise ModelConfigError(f"profile 不存在: {name}", error_type="profile_not_found")
        return profile

    def save_profile(
        self,
        profile: ModelProfile,
        *,
        api_key: str | None = None,
        make_active: bool = True,
    ) -> ModelProfile:
        profile.validate()
        config = self.load()
        old = config.profiles.get(profile.name)
        updated = profile
        new_ref: str | None = None
        if api_key:
            new_ref = f"dca-model-{uuid.uuid4().hex}"
            self.credentials.set(new_ref, api_key)
            updated = replace(profile, credential_ref=new_ref)
        elif old is not None and old.credential_ref:
            updated = replace(profile, credential_ref=old.credential_ref)
        profiles = dict(config.profiles)
        profiles[updated.name] = updated
        active = updated.name if make_active else config.active_profile
        try:
            self.store.save(ModelConfig(active_profile=active, profiles=profiles))
        except Exception:
            if new_ref is not None:
                with suppress(Exception):
                    self.credentials.delete(new_ref)
            raise
        return updated

    def set_active(self, name: str) -> None:
        config = self.load()
        if name not in config.profiles:
            raise ModelConfigError(f"profile 不存在: {name}", error_type="profile_not_found")
        self.store.save(ModelConfig(active_profile=name, profiles=config.profiles))

    def delete_profile(self, name: str) -> None:
        config = self.load()
        profile = config.profiles.get(name)
        if profile is None:
            return
        profiles = dict(config.profiles)
        profiles.pop(name, None)
        active = "" if config.active_profile == name else config.active_profile
        self.store.save(ModelConfig(active_profile=active, profiles=profiles))
        if profile.credential_ref:
            self.credentials.delete(profile.credential_ref)

    def clear_key(self, name: str) -> None:
        config = self.load()
        profile = config.profiles.get(name)
        if profile is None:
            raise ModelConfigError(f"profile 不存在: {name}", error_type="profile_not_found")
        if profile.credential_ref:
            self.credentials.delete(profile.credential_ref)
        self.store.save(
            ModelConfig(
                active_profile=config.active_profile,
                profiles={**config.profiles, name: replace(profile, credential_ref="")},
            )
        )

    def resolve(self, name: str | None = None) -> ResolvedModel:
        config = self.load()
        selected = name or config.active_profile
        if not selected:
            raise ModelConfigError("没有活动模型配置", error_type="no_active_profile")
        profile = config.profiles.get(selected)
        if profile is None:
            raise ModelConfigError(f"profile 不存在: {selected}", error_type="profile_not_found")
        key = self._lookup_key(profile)
        if not key:
            raise ModelConfigError(
                f"profile {selected!r} 没有可用 API key", error_type="credential_missing"
            )
        return ResolvedModel(profile, key)

    def _lookup_key(self, profile: ModelProfile) -> str | None:
        if profile.credential_ref:
            return self.credentials.get(profile.credential_ref)
        return provider_env_api_key(profile.provider)

    def _has_effective_key(self, profile: ModelProfile) -> bool:
        try:
            return bool(self._lookup_key(profile))
        except CredentialStoreError:
            return False

    def create_model(self, name: str | None = None) -> Any:
        return self._model_factory(self.resolve(name))

    def test_connection(self, name: str | None = None) -> dict[str, Any]:
        resolved = self.resolve(name)
        return self.test_profile(resolved.profile, resolved.api_key)

    def test_profile(self, profile: ModelProfile, api_key: str | None = None) -> dict[str, Any]:
        profile.validate()
        key = api_key
        if not key:
            key = self._lookup_key(profile)
        if not key:
            return {
                "ok": False,
                "category": "credential_missing",
                "error": "没有可用 API key",
                "profile": profile.name,
            }
        resolved = ResolvedModel(profile, key)
        model = self._model_factory(resolved)
        try:
            reply = model.invoke("Reply with exactly: OK")
        except Exception as exc:
            return {
                "ok": False,
                "category": _classify_connection_error(exc),
                "error": _redact_with_key(str(exc), key),
                "profile": profile.name,
            }
        content = getattr(reply, "content", reply)
        return {
            "ok": True,
            "profile": profile.name,
            "response": _redact_with_key(str(content), key)[:200],
        }

    def _has_credential(self, ref: str) -> bool:
        try:
            return bool(self.credentials.get(ref))
        except CredentialStoreError:
            return False


@dataclass(frozen=True)
class StartupModel:
    model: Any | None
    label: str
    source: str
    profile_name: str = ""


def select_startup_model(
    service: ModelConfigService,
    *,
    explicit_model: str | None,
    env_model: str | None,
) -> StartupModel:
    """Resolve the TUI startup model without silently overriding precedence.

    explicit CLI > persisted active profile > DCA_MODEL environment > unconfigured.
    A persisted active profile without a usable key is an error rather than a
    silent fallback to different credentials.
    """
    if explicit_model:
        return StartupModel(explicit_model, explicit_model, "explicit")
    try:
        config = service.load()
    except ModelConfigError:
        raise
    if config.active_profile:
        resolved = service.resolve(config.active_profile)
        model = service.create_model(config.active_profile)
        return StartupModel(
            model,
            f"{resolved.profile.provider}:{resolved.profile.model_name}",
            "persisted",
            config.active_profile,
        )
    if env_model:
        return StartupModel(env_model, env_model, "environment")
    return StartupModel(None, "unconfigured", "none")


def build_chat_model(resolved: ResolvedModel) -> Any:
    """Create a real LangChain chat model from the resolved profile.

    Only providers implemented by an installed adapter are accepted.  Unknown
    providers fail instead of silently falling back to OpenAI.
    """
    profile = resolved.profile
    if profile.provider not in {"openai", "openai-compatible", "deepseek"}:
        raise UnsupportedProviderError(f"不支持的 provider: {profile.provider}")
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ModelConfigError(
            "openai 模型适配器未安装；执行 uv sync --extra openai",
            error_type="model_adapter_missing",
        ) from exc
    kwargs: dict[str, Any] = {
        "model": profile.model_name,
        "api_key": resolved.api_key,
        "temperature": profile.temperature,
        "timeout": profile.timeout_s,
        "streaming": True,
    }
    base_url = effective_base_url(profile)
    if base_url:
        kwargs["base_url"] = base_url
    if profile.max_output_tokens is not None:
        # OpenAI SDK 1.x normalizes ChatOpenAI(max_tokens=...) to
        # max_completion_tokens; DeepSeek's documented Chat Completions parameter
        # is max_tokens, so send that explicitly instead.
        if profile.provider == "deepseek":
            kwargs["extra_body"] = {"max_tokens": profile.max_output_tokens}
        else:
            kwargs["max_completion_tokens"] = profile.max_output_tokens
    if profile.provider in {"openai-compatible", "deepseek"}:
        kwargs["use_responses_api"] = False
    if profile.provider == "deepseek":
        # DeepSeek enables thinking by default.  Its tool-call protocol requires
        # reasoning_content to be replayed on later turns; we have not verified
        # that LangChain does that, so this first integration disables thinking.
        kwargs["reasoning_effort"] = "none"
    return ChatOpenAI(**kwargs)


def _validate_profile_name(name: str) -> None:
    if (
        not name
        or len(name) > 64
        or any(
            ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for ch in name
        )
    ):
        raise ModelConfigError(
            "profile 名只能包含字母、数字、点、下划线和连字符（<=64）",
            error_type="invalid_profile",
        )


def _valid_model_id(value: str) -> bool:
    return bool(value.strip()) and not any(ch in value for ch in "\x00\r\n")


def _validate_base_url(value: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ModelConfigError("base_url 必须是有效 http(s) URL", error_type="invalid_base_url")
    if parsed.username or parsed.password:
        raise ModelConfigError("base_url 不能包含用户名或密码", error_type="invalid_base_url")
    if parsed.query or parsed.fragment:
        raise ModelConfigError("base_url 不能包含 query/fragment", error_type="invalid_base_url")


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _redact_with_key(text: str, key: str) -> str:
    if key:
        text = text.replace(key, "<redacted>")
    return redact_text(text)


def _classify_connection_error(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    status = getattr(exc, "status_code", None)
    if status == 401 or "authentication" in name:
        return "authentication_failed"
    if status == 402:
        return "insufficient_balance"
    if status == 404 or "notfound" in name:
        return "model_not_found"
    if status in (400, 422) or "badrequest" in name:
        return "invalid_request"
    if status == 429 or "ratelimit" in name or "rate_limit" in name:
        return "rate_limited"
    if "timeout" in name:
        return "timeout"
    if "connection" in name or "network" in name:
        return "connection_failed"
    if status is not None and int(status) >= 500:
        return "server_error"
    return "unknown_error"


__all__ = [
    "DEEPSEEK_DEFAULT_BASE_URL",
    "DEEPSEEK_DEFAULT_MODEL",
    "PROVIDER_DEFAULT_BASE_URLS",
    "PROVIDER_DEFAULT_MODELS",
    "PROVIDER_ENV_KEYS",
    "PROVIDER_LABELS",
    "CredentialStore",
    "CredentialStoreError",
    "MemoryCredentialStore",
    "ModelConfig",
    "ModelConfigError",
    "ModelConfigService",
    "ModelConfigStore",
    "ModelProfile",
    "ResolvedModel",
    "SUPPORTED_PROVIDERS",
    "UnavailableCredentialStore",
    "WindowsCredentialStore",
    "build_chat_model",
    "create_credential_store",
    "default_config_path",
    "effective_base_url",
    "provider_env_key",
    "workspace_config_path",
]
