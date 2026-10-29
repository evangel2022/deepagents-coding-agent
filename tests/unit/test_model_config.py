from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from tests.support import ScriptedModel

from dca.errors import UsageError
from dca.model_config import (
    DEEPSEEK_DEFAULT_BASE_URL,
    DEEPSEEK_DEFAULT_MODEL,
    SUPPORTED_PROVIDERS,
    CredentialStoreError,
    MemoryCredentialStore,
    ModelConfigError,
    ModelConfigService,
    ModelConfigStore,
    ModelProfile,
    ResolvedModel,
    UnavailableCredentialStore,
    build_chat_model,
    effective_base_url,
    provider_env_key,
    select_startup_model,
)
from dca.services.workspace import WorkspaceService
from dca.tui.controller import TuiController


def _service(tmp_path: Path) -> tuple[ModelConfigService, MemoryCredentialStore, Path]:
    path = tmp_path / "config.json"
    credentials = MemoryCredentialStore()
    return ModelConfigService(ModelConfigStore(path), credentials), credentials, path


def _profile(name: str = "default", model: str = "gpt-test") -> ModelProfile:
    return ModelProfile(name=name, provider="openai", model_name=model, timeout_s=30)


def test_profile_roundtrip_and_multiple_profiles(tmp_path: Path) -> None:
    service, _credentials, path = _service(tmp_path)
    service.save_profile(_profile("default"), api_key="secret-one")
    service.save_profile(_profile("dev", "gpt-dev"), api_key="secret-two", make_active=True)
    loaded = service.load()
    assert loaded.active_profile == "dev"
    assert set(loaded.profiles) == {"default", "dev"}
    assert loaded.profiles["dev"].model_name == "gpt-dev"
    raw = path.read_text(encoding="utf-8")
    assert "secret-one" not in raw
    assert "secret-two" not in raw
    assert "credential_ref" in raw


def test_profile_validation_and_url_rules(tmp_path: Path) -> None:
    service, _credentials, _path = _service(tmp_path)
    with pytest.raises(ModelConfigError):
        service.save_profile(ModelProfile(name="x", provider="openai", model_name=""))
    with pytest.raises(ModelConfigError):
        service.save_profile(
            ModelProfile(
                name="x",
                provider="openai",
                model_name="m",
                base_url="ftp://example.com",
            )
        )
    with pytest.raises(ModelConfigError):
        service.save_profile(
            ModelProfile(
                name="x",
                provider="openai-compatible",
                model_name="m",
            )
        )
    with pytest.raises(ModelConfigError):
        service.save_profile(
            ModelProfile(name="x", provider="openai", model_name="m", temperature=3)
        )


def test_blank_key_preserves_existing_credential(tmp_path: Path) -> None:
    service, credentials, path = _service(tmp_path)
    first = service.save_profile(_profile(), api_key="old-secret")
    second = service.save_profile(
        ModelProfile(name="default", provider="openai", model_name="changed"),
        api_key=None,
    )
    assert second.credential_ref == first.credential_ref
    assert credentials.get(second.credential_ref) == "old-secret"
    assert "old-secret" not in path.read_text(encoding="utf-8")


def test_credential_set_failure_does_not_replace_config(tmp_path: Path) -> None:
    class FailingStore(MemoryCredentialStore):
        def set(self, ref: str, secret: str) -> None:
            raise CredentialStoreError("backend down", error_type="credential_write_failed")

    path = tmp_path / "config.json"
    service = ModelConfigService(ModelConfigStore(path), MemoryCredentialStore())
    service.save_profile(_profile(), api_key="old")
    before = path.read_text(encoding="utf-8")
    failing = ModelConfigService(ModelConfigStore(path), FailingStore())
    with pytest.raises(CredentialStoreError):
        failing.save_profile(_profile(model="new"), api_key="new")
    assert path.read_text(encoding="utf-8") == before


def test_config_save_failure_keeps_old_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    credentials = MemoryCredentialStore()
    service = ModelConfigService(ModelConfigStore(path), credentials)
    service.save_profile(_profile(), api_key="old")
    before = path.read_text(encoding="utf-8")

    def fail_save(config: object) -> None:
        del config
        raise OSError("disk full")

    service.store.save = fail_save  # type: ignore[method-assign]
    with pytest.raises(OSError):
        service.save_profile(_profile(model="new"), api_key="new")
    assert path.read_text(encoding="utf-8") == before
    assert "new" not in credentials._values.values()


def test_config_directory_permission_error_is_actionable(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    service = ModelConfigService(ModelConfigStore(blocked / "config.json"), MemoryCredentialStore())
    with pytest.raises(ModelConfigError) as exc:
        service.save_profile(_profile(), api_key="secret")
    assert exc.value.error_type == "config_write_failed"
    assert "DCA_CONFIG_HOME" in str(exc.value)
    assert "secret" not in str(exc.value)


def test_config_home_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DCA_CONFIG_HOME", str(tmp_path / "custom"))
    from dca.model_config import default_config_path, workspace_config_path

    assert default_config_path() == tmp_path / "custom" / "config.json"
    assert workspace_config_path(tmp_path) == tmp_path / "custom" / "config.json"


def test_workspace_config_path_is_inside_workspace(tmp_path: Path) -> None:
    from dca.model_config import workspace_config_path

    assert workspace_config_path(tmp_path) == tmp_path.resolve() / ".dca" / "model-config.json"


def test_unavailable_backend_never_falls_back_to_plaintext(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    service = ModelConfigService(ModelConfigStore(path), UnavailableCredentialStore())
    with pytest.raises(CredentialStoreError):
        service.save_profile(_profile(), api_key="secret")
    assert not path.exists()


def test_corrupt_config_has_explicit_error(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{bad", encoding="utf-8")
    with pytest.raises(ModelConfigError) as exc:
        ModelConfigStore(path).load()
    assert exc.value.error_type == "config_corrupt"


def test_legacy_plaintext_key_is_detected_not_deleted(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "active_profile": "default",
                "profiles": {
                    "default": {
                        "provider": "openai",
                        "model_name": "m",
                        "api_key": "do-not-read",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ModelConfigError) as exc:
        ModelConfigStore(path).load()
    assert exc.value.error_type == "legacy_plaintext_secret"
    assert path.read_text(encoding="utf-8") == before


def test_model_factory_receives_real_params(tmp_path: Path) -> None:
    captured: list[ResolvedModel] = []

    def factory(resolved: ResolvedModel) -> object:
        captured.append(resolved)
        return object()

    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"), MemoryCredentialStore(), model_factory=factory
    )
    service.credentials.set("ref", "secret")
    service.save_profile(
        ModelProfile(
            name="default",
            provider="openai-compatible",
            model_name="my-model",
            base_url="https://gateway.example/v1",
            temperature=0.3,
            max_output_tokens=123,
            timeout_s=42,
            credential_ref="ref",
        ),
        api_key="secret",
    )
    service.create_model("default")
    assert captured[0].profile.base_url == "https://gateway.example/v1"
    assert captured[0].profile.temperature == 0.3
    assert captured[0].profile.max_output_tokens == 123
    assert captured[0].api_key == "secret"


def test_real_chat_model_receives_base_url_and_params() -> None:
    resolved = ResolvedModel(
        ModelProfile(
            name="default",
            provider="openai-compatible",
            model_name="my-model",
            base_url="https://gateway.example/v1",
            temperature=0.4,
            max_output_tokens=99,
            timeout_s=12,
        ),
        "sk-not-real",
    )
    model = build_chat_model(resolved)
    assert model.model_name == "my-model"
    assert model.openai_api_base == "https://gateway.example/v1"
    assert model.temperature == 0.4
    assert model.max_tokens == 99
    assert model.request_timeout == 12


def test_deepseek_provider_defaults_and_factory() -> None:
    assert "deepseek" in SUPPORTED_PROVIDERS
    assert DEEPSEEK_DEFAULT_MODEL == "deepseek-flash"
    assert DEEPSEEK_DEFAULT_BASE_URL == "https://api.deepseek.com"
    assert provider_env_key("deepseek") == "DEEPSEEK_API_KEY"
    profile = ModelProfile(
        name="deepseek",
        provider="deepseek",
        model_name=DEEPSEEK_DEFAULT_MODEL,
        base_url="",
        temperature=0.2,
        max_output_tokens=99,
        timeout_s=12,
    )
    assert effective_base_url(profile) == DEEPSEEK_DEFAULT_BASE_URL
    model = build_chat_model(ResolvedModel(profile, "not-a-real-key"))
    assert model.model_name == "deepseek-flash"
    assert model.openai_api_base == "https://api.deepseek.com"
    assert model.use_responses_api is False
    assert model.reasoning_effort == "none"
    payload = model._get_request_payload([{"role": "user", "content": "hi"}])
    assert payload["reasoning_effort"] == "none"
    assert payload["extra_body"]["max_tokens"] == 99
    assert "max_completion_tokens" not in payload


def test_deepseek_rejects_documented_token_overflow() -> None:
    profile = ModelProfile(
        name="deepseek",
        provider="deepseek",
        model_name="deepseek-flash",
        max_output_tokens=393_217,
    )
    with pytest.raises(ModelConfigError) as exc:
        profile.validate()
    assert exc.value.error_type == "invalid_max_tokens"


def test_deepseek_env_key_is_not_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-secret-not-in-config")
    path = tmp_path / "config.json"
    service = ModelConfigService(ModelConfigStore(path), MemoryCredentialStore())
    service.save_profile(
        ModelProfile(name="default", provider="deepseek", model_name="deepseek-flash"),
        api_key=None,
    )
    assert service.resolve("default").api_key == "env-secret-not-in-config"
    assert service.snapshot()["profiles"]["default"]["has_api_key"] is True
    assert "env-secret-not-in-config" not in path.read_text(encoding="utf-8")


def test_deepseek_env_key_does_not_mask_missing_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "env-secret")
    path = tmp_path / "config.json"
    credentials = MemoryCredentialStore()
    service = ModelConfigService(ModelConfigStore(path), credentials)
    service.save_profile(
        ModelProfile(name="default", provider="deepseek", model_name="deepseek-flash"),
        api_key="stored-secret",
    )
    loaded = service.load()
    assert loaded.profiles["default"].credential_ref
    credentials.delete(loaded.profiles["default"].credential_ref)
    with pytest.raises(ModelConfigError) as exc:
        service.resolve("default")
    assert exc.value.error_type == "credential_missing"


def test_connection_success_failure_and_timeout(tmp_path: Path) -> None:
    class FakeModel:
        def __init__(self, exc: Exception | None = None) -> None:
            self.exc = exc

        def invoke(self, prompt: str) -> object:
            assert prompt
            if self.exc:
                raise self.exc
            return type("Reply", (), {"content": "OK"})()

    services = []
    for exc in (None, TimeoutError("slow"), RuntimeError("network down")):
        services.append(
            ModelConfigService(
                ModelConfigStore(tmp_path / f"{len(services)}.json"),
                MemoryCredentialStore(),
                model_factory=lambda _resolved, exc=exc: FakeModel(exc),
            )
        )
    service = services[0]
    service.save_profile(_profile(), api_key="key")
    assert service.test_connection("default")["ok"] is True
    service = services[1]
    service.save_profile(_profile(), api_key="key")
    assert service.test_connection("default")["category"] == "timeout"
    service = services[2]
    service.save_profile(_profile(), api_key="key")
    assert service.test_connection("default")["ok"] is False
    assert "key" not in str(service.test_connection("default"))


def test_connection_redacts_secret_in_error(tmp_path: Path) -> None:
    class SecretError(Exception):
        status_code = 401

    class SecretModel:
        def invoke(self, prompt: str) -> object:
            raise SecretError(f"bad sk-secret for {prompt}")

    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: SecretModel(),
    )
    service.save_profile(_profile(), api_key="sk-secret")
    result = service.test_connection("default")
    assert result["category"] == "authentication_failed"
    assert "sk-secret" not in str(result)


def test_startup_priority_and_missing_key(tmp_path: Path) -> None:
    service, _credentials, _path = _service(tmp_path)
    assert (
        select_startup_model(service, explicit_model="x:y", env_model="env:z").source == "explicit"
    )
    assert (
        select_startup_model(service, explicit_model=None, env_model="env:z").source
        == "environment"
    )
    service.save_profile(_profile(), api_key="key")
    startup = select_startup_model(service, explicit_model=None, env_model="env:z")
    assert startup.source == "persisted"
    assert startup.profile_name == "default"
    service.clear_key("default")
    with pytest.raises(ModelConfigError):
        select_startup_model(service, explicit_model=None, env_model="env:z")


def test_controller_selector_switches_provider_model(tmp_path: Path) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: object(),
    )
    service.save_profile(
        ModelProfile(name="ds", provider="deepseek", model_name="deepseek-flash"),
        api_key="test-key",
    )
    controller = TuiController(
        WorkspaceService(tmp_path), "old:model", max_repairs=0, model_config=service
    )
    assert controller.select_model("deepseek:deepseek-flash") == "ds"
    assert controller.model_label == "deepseek:deepseek-flash"
    assert service.load().active_profile == "ds"


def test_apply_profile_failure_keeps_old_model_and_busy_rejects_switch(
    tmp_path: Path,
) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: (_ for _ in ()).throw(RuntimeError("factory down")),
    )
    service.save_profile(
        ModelProfile(name="default", provider="openai", model_name="m"),
        api_key="secret",
    )
    old = ScriptedModel(responses=[AIMessage(content="old")])
    controller = TuiController(
        WorkspaceService(tmp_path),
        old,
        max_repairs=0,
        model_config=service,
    )
    with pytest.raises(RuntimeError):
        controller.apply_profile("default")
    assert controller.model is old
    assert controller.active_profile == ""
    controller._busy = True
    with pytest.raises(UsageError):
        controller.apply_profile("default")
    with pytest.raises(UsageError):
        controller.apply_profile("default")


@pytest.mark.windows_only
def test_windows_credential_manager_real_integration(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows only")
    from dca.model_config import WindowsCredentialStore

    store = WindowsCredentialStore()
    ref = "dca-test-" + "9f7c6d"
    try:
        store.set(ref, "real-credential-value")
        assert store.get(ref) == "real-credential-value"
        assert store.delete(ref) is True
        assert store.get(ref) is None
    finally:
        store.delete(ref)
