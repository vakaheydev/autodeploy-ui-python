"""Whitelisted server-side configuration exposed to the localhost UI.

Secret values are deliberately write-only: snapshots contain only the
``configured`` flag.  The browser can replace or explicitly clear a secret,
but it can never retrieve the value stored in ``.env``.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from config.environments import (
    CERT_PATH_KEY,
    ENVIRONMENTS,
    GRAVITEE_REPO_PATH_KEY,
    ITSM_LOGIN_KEY,
    ITSM_PASSWORD_KEY,
    LOGIN_KEY,
    OPENCODE_ALLOWED_MCP_KEY,
    OPENCODE_CONNECT_TIMEOUT_KEY,
    OPENCODE_MAX_CONTEXT_CHARS_KEY,
    OPENCODE_LOG_LEVEL_KEY,
    OPENCODE_MODEL_ID_KEY,
    OPENCODE_MESSAGE_QUEUE_KEY,
    OPENCODE_PROVIDER_ID_KEY,
    OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY,
    OPENCODE_REFERENCE_INLINE_MAX_ITEMS_KEY,
    OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY,
    OPENCODE_REPOSITORY_GIT_PULL_KEY,
    OPENCODE_REPOSITORY_MCP_KEY,
    OPENCODE_REQUEST_TIMEOUT_KEY,
    OPENCODE_SERVER_PASSWORD_KEY,
    OPENCODE_SERVER_URL_KEY,
    OPENCODE_SERVER_USERNAME_KEY,
    OPENCODE_STARTUP_TIMEOUT_KEY,
    TFS_TOKEN_KEY,
    gravitee_token_key,
)
from core.env_manager import EnvManager
from core.logging_setup import OPENCODE_LOG_LEVELS, set_opencode_log_level
from opencode_integration.manager import DEFAULT_SERVER_URL, OpenCodeManager
from webapp.extensions import (
    ENVIRONMENT_HOOK_KEY,
    FORM_REGISTRAR_KEY,
    PLUGIN_REGISTRAR_KEY,
    REFERENCE_HANDLER_FACTORY_KEY,
    SEARCH_CATALOG_FACTORY_KEY,
    SERVICE_PROVIDER_KEY,
    TICKET_PROVIDER_KEY,
)


@dataclass(frozen=True)
class SettingSpec:
    key: str
    label: str
    group: str
    kind: str = "text"  # text | secret | number | boolean | path | select
    default: str = ""
    description: str = ""
    required: bool = False
    restart_required: bool = False
    minimum: float | None = None
    maximum: float | None = None
    picker: str = ""  # file | directory | mcp | mcp_multi
    choices: tuple[str, ...] = ()


class SettingsValidationError(ValueError):
    """A settings validation error tied to one or more UI fields."""

    def __init__(self, message: str, *fields: str) -> None:
        super().__init__(message)
        self.fields = tuple(dict.fromkeys(field for field in fields if field))


def _specs() -> tuple[SettingSpec, ...]:
    access = [
        SettingSpec(LOGIN_KEY, "Логин пользователя", "Доступ", required=True),
        SettingSpec(TFS_TOKEN_KEY, "TFS / Azure DevOps token", "Доступ", "secret"),
        SettingSpec(ITSM_LOGIN_KEY, "ITSM login", "Доступ"),
        SettingSpec(ITSM_PASSWORD_KEY, "ITSM password", "Доступ", "secret"),
    ]
    access.extend(
        SettingSpec(
            gravitee_token_key(environment.key),
            f"Gravitee token · {environment.label}",
            "Доступ",
            "secret",
        )
        for environment in ENVIRONMENTS
    )
    return tuple(access) + (
        SettingSpec(
            GRAVITEE_REPO_PATH_KEY,
            "Путь к Gravitee Repository",
            "Общие",
            "path",
            picker="directory",
        ),
        SettingSpec(
            CERT_PATH_KEY, "Путь к сертификату", "Общие", "path",
            picker="file",
        ),
        SettingSpec(
            "AUTODEPLOY_PORT", "Порт веб-сервера", "Общие", "number", "8765",
            "Применится после перезапуска.", restart_required=True,
            minimum=1, maximum=65535,
        ),
        SettingSpec(
            "AUTODEPLOY_OPENCODE_AUTO_CONNECT", "Автоподключение OpenCode", "OpenCode",
            "boolean", "true", "Применится после перезапуска.", restart_required=True,
        ),
        SettingSpec(
            OPENCODE_MESSAGE_QUEUE_KEY, "Очередь сообщений Copilot", "OpenCode",
            "boolean", "true",
            "Только OpenCode v2. До 10 сообщений ожидают завершения текущего запроса. "
            "Остановка или ошибка приостанавливает очередь. Применяется без перезапуска.",
        ),
        SettingSpec(
            "AUTODEPLOY_OPEN_BROWSER", "Открывать браузер при старте", "Общие",
            "boolean", "true", "Применится после перезапуска.", restart_required=True,
        ),
        SettingSpec(
            "AUTODEPLOY_MAX_REQUEST_BYTES", "Максимальный размер API-запроса", "Общие",
            "number", str(2 * 1024 * 1024), "Применится после перезапуска.",
            restart_required=True, minimum=64 * 1024, maximum=100 * 1024 * 1024,
        ),
        SettingSpec(
            "AUTODEPLOY_MCP_ENABLED", "Встроенный MCP Server", "OpenCode",
            "boolean", "false",
            "Публикует инструменты AutoDeploy на /api/mcp и подключает их к Copilot.",
            restart_required=True,
        ),
        SettingSpec(
            OPENCODE_LOG_LEVEL_KEY,
            "Уровень логирования OpenCode",
            "OpenCode",
            "select",
            "INFO",
            "Уровень для отдельного файла opencode.log. OFF отключает записи, но не чтение stdout/stderr.",
            choices=OPENCODE_LOG_LEVELS,
        ),
        SettingSpec(
            OPENCODE_SERVER_URL_KEY, "Адрес сервера", "OpenCode", "text",
            DEFAULT_SERVER_URL, "Разрешён только localhost URL.",
        ),
        SettingSpec(
            OPENCODE_SERVER_USERNAME_KEY, "Basic Auth username", "OpenCode", "text",
            "opencode", "Только OpenCode v1. В OpenCode v2 логин всегда opencode.",
        ),
        SettingSpec(
            OPENCODE_SERVER_PASSWORD_KEY, "Basic Auth password", "OpenCode", "secret",
        ),
        SettingSpec(OPENCODE_PROVIDER_ID_KEY, "Provider ID", "OpenCode"),
        SettingSpec(OPENCODE_MODEL_ID_KEY, "Model ID", "OpenCode"),
        SettingSpec(
            OPENCODE_CONNECT_TIMEOUT_KEY, "Connect timeout, sec", "OpenCode", "number",
            "10", minimum=0.1, maximum=600,
        ),
        SettingSpec(
            OPENCODE_STARTUP_TIMEOUT_KEY, "Startup timeout, sec", "OpenCode", "number",
            "20", minimum=0.1, maximum=600,
        ),
        SettingSpec(
            OPENCODE_REQUEST_TIMEOUT_KEY, "Request timeout, sec", "OpenCode", "number",
            "120", minimum=0.1, maximum=3600,
        ),
        SettingSpec(
            OPENCODE_MAX_CONTEXT_CHARS_KEY, "Максимум символов контекста", "OpenCode",
            "number", "120000", minimum=10_000, maximum=500_000,
        ),
        SettingSpec(
            OPENCODE_REFERENCE_INLINE_MAX_ITEMS_KEY, "Inline-элементов справочника", "OpenCode",
            "number", "99", minimum=1, maximum=10_000,
        ),
        SettingSpec(
            OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY, "Размер одного inline-справочника", "OpenCode",
            "number", "24576", minimum=256, maximum=2 * 1024 * 1024,
        ),
        SettingSpec(
            OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY, "Общий размер inline-справочников", "OpenCode",
            "number", "49152", minimum=256, maximum=4 * 1024 * 1024,
        ),
        SettingSpec(
            OPENCODE_ALLOWED_MCP_KEY, "Разрешённые MCP", "OpenCode", "text", "",
            "Имена через запятую. Изменение применяется к новой AI-сессии.",
            picker="mcp_multi",
        ),
        SettingSpec(
            OPENCODE_REPOSITORY_MCP_KEY, "JSON Repository MCP", "OpenCode", "text", "",
            "Имя read-only MCP сервера.",
            picker="mcp",
        ),
        SettingSpec(
            OPENCODE_REPOSITORY_GIT_PULL_KEY, "Разрешать запрос git pull", "OpenCode",
            "boolean", "true", "По умолчанию git pull требует подтверждения. Точечное правило инструмента в панели MCP имеет приоритет.",
        ),
        SettingSpec(
            SERVICE_PROVIDER_KEY, "Фабрика корпоративных сервисов", "Расширения", "text", "",
            "package.module:callable", restart_required=True,
        ),
        SettingSpec(
            FORM_REGISTRAR_KEY, "Регистратор корпоративных форм", "Расширения", "text", "",
            "package.module:callable", restart_required=True,
        ),
        SettingSpec(
            REFERENCE_HANDLER_FACTORY_KEY, "Фабрика справочников", "Расширения", "text", "",
            "package.module:callable", restart_required=True,
        ),
        SettingSpec(
            SEARCH_CATALOG_FACTORY_KEY,
            "Фабрика каталогов глобального поиска",
            "Расширения",
            "text",
            "",
            "package.module:callable; задаёт ReferenceConfig для API и приложений",
            restart_required=True,
        ),
        SettingSpec(
            ENVIRONMENT_HOOK_KEY,
            "Фабрика hook переключения окружения",
            "Расширения",
            "text",
            "",
            "package.module:callable; factory(env_manager) возвращает hook(previous, current)",
            restart_required=True,
        ),
        SettingSpec(
            PLUGIN_REGISTRAR_KEY,
            "Регистратор корпоративных плагинов",
            "Расширения",
            "text",
            "",
            "package.module:callable; регистрирует серверные custom pages",
            restart_required=True,
        ),
        SettingSpec(
            TICKET_PROVIDER_KEY,
            "Фабрика раздела заявок",
            "Расширения",
            "text",
            "",
            "package.module:callable; factory(env_manager) возвращает TicketProvider",
            restart_required=True,
        ),
        SettingSpec(
            "AUTODEPLOY_UPDATE_MANIFEST_URL", "TFS manifest URL", "Обновления", "text", "",
            "HTTPS URL корпоративного update manifest.", restart_required=True,
        ),
        SettingSpec(
            "AUTODEPLOY_UPDATE_PROVIDER", "Фабрика update provider", "Обновления", "text", "",
            "package.module:callable", restart_required=True,
        ),
        SettingSpec(
            "AUTODEPLOY_UPDATE_TIMEOUT", "Update timeout, sec", "Обновления", "number", "30",
            restart_required=True, minimum=1, maximum=1800,
        ),
    )


SETTING_SPECS = _specs()
SETTING_BY_KEY = {item.key: item for item in SETTING_SPECS}
SECRET_KEYS = frozenset(item.key for item in SETTING_SPECS if item.kind == "secret")


def settings_snapshot(env_manager: EnvManager) -> dict[str, Any]:
    saved = env_manager.load()
    groups: list[dict[str, Any]] = []
    for group_name in dict.fromkeys(item.group for item in SETTING_SPECS):
        fields = []
        for spec in (item for item in SETTING_SPECS if item.group == group_name):
            raw = saved.get(spec.key, spec.default)
            document = asdict(spec)
            document["configured"] = bool(raw)
            document["value"] = None if spec.kind == "secret" else _public_value(spec, raw)
            fields.append(document)
        groups.append({"name": group_name, "fields": fields})
    return {"groups": groups}


def update_settings(
    env_manager: EnvManager,
    manager: OpenCodeManager,
    updates: Mapping[str, Any],
    clear: Iterable[str],
) -> dict[str, Any]:
    clear_keys = list(dict.fromkeys(str(key) for key in clear))
    if len(updates) + len(clear_keys) > len(SETTING_SPECS):
        raise ValueError("Слишком много настроек в одном запросе")
    unknown = sorted((set(updates) | set(clear_keys)) - set(SETTING_BY_KEY))
    if unknown:
        raise ValueError("Неизвестные настройки: " + ", ".join(unknown))
    non_secret_clear = sorted(set(clear_keys) - SECRET_KEYS)
    if non_secret_clear:
        raise ValueError("Явная очистка разрешена только для секретов")

    normalized: dict[str, str] = {}
    for key, value in updates.items():
        spec = SETTING_BY_KEY[key]
        normalized[key] = _normalize(spec, value)
    for key in clear_keys:
        normalized[key] = ""

    merged = env_manager.load()
    merged.update(normalized)
    _validate_relations(merged)
    env_manager.save(normalized)
    if OPENCODE_LOG_LEVEL_KEY in normalized:
        set_opencode_log_level(merged[OPENCODE_LOG_LEVEL_KEY])
    _configure_opencode(manager, merged)
    restart_required = any(
        SETTING_BY_KEY[key].restart_required for key in normalized
    )
    return {
        **settings_snapshot(env_manager),
        "saved_keys": sorted(normalized),
        "restart_required": restart_required,
        "reconnect_opencode": any(
            key.startswith("OPENCODE_SERVER_") or key == "AUTODEPLOY_MCP_ENABLED"
            for key in normalized
        ),
    }


def _public_value(spec: SettingSpec, raw: str) -> str | bool:
    if spec.kind == "boolean":
        return str(raw).strip().casefold() in {"1", "true", "yes", "on"}
    return str(raw)


def _normalize(spec: SettingSpec, value: Any) -> str:
    if spec.kind == "boolean":
        if isinstance(value, bool):
            return "true" if value else "false"
        lowered = str(value).strip().casefold()
        if lowered not in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
            raise SettingsValidationError(
                f"{spec.label}: ожидается true/false", spec.key
            )
        return "true" if lowered in {"1", "true", "yes", "on"} else "false"
    if value is None or isinstance(value, (dict, list)):
        raise SettingsValidationError(
            f"{spec.label}: ожидается строковое значение", spec.key
        )
    text = str(value)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise SettingsValidationError(f"{spec.label}: переносы строк запрещены", spec.key)
    limit = 16_384 if spec.kind == "secret" else 4_096
    if len(text) > limit:
        raise SettingsValidationError(f"{spec.label}: значение слишком длинное", spec.key)
    if spec.kind == "secret":
        if not text:
            raise SettingsValidationError(
                f"{spec.label}: пустое значение не меняет секрет; используйте явную очистку",
                spec.key,
            )
        return text
    text = text.strip()
    if spec.choices:
        canonical = next(
            (choice for choice in spec.choices if choice.casefold() == text.casefold()),
            None,
        )
        if canonical is None:
            raise SettingsValidationError(
                f"{spec.label}: выберите одно из значений: {', '.join(spec.choices)}",
                spec.key,
            )
        text = canonical
    if spec.required and not text:
        raise SettingsValidationError(f"{spec.label}: обязательное значение", spec.key)
    if spec.kind == "number":
        try:
            number = float(text)
        except ValueError as exc:
            raise SettingsValidationError(f"{spec.label}: ожидается число", spec.key) from exc
        if not math.isfinite(number):
            raise SettingsValidationError(f"{spec.label}: число должно быть конечным", spec.key)
        if spec.minimum is not None and number < spec.minimum:
            raise SettingsValidationError(f"{spec.label}: минимум {spec.minimum:g}", spec.key)
        if spec.maximum is not None and number > spec.maximum:
            raise SettingsValidationError(f"{spec.label}: максимум {spec.maximum:g}", spec.key)
        return str(int(number)) if number.is_integer() else str(number)
    return text


def _validate_relations(values: Mapping[str, str]) -> None:
    provider = values.get(OPENCODE_PROVIDER_ID_KEY, "").strip()
    model = values.get(OPENCODE_MODEL_ID_KEY, "").strip()
    if bool(provider) != bool(model):
        raise SettingsValidationError(
            "OpenCode Provider ID и Model ID задаются вместе",
            OPENCODE_PROVIDER_ID_KEY,
            OPENCODE_MODEL_ID_KEY,
        )
    inline = int(values.get(OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY, "24576") or 24576)
    total = int(values.get(OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY, "49152") or 49152)
    if total < inline:
        raise SettingsValidationError(
            "Общий размер inline-справочников не может быть меньше одного справочника",
            OPENCODE_REFERENCE_INLINE_MAX_BYTES_KEY,
            OPENCODE_REFERENCE_INLINE_TOTAL_BYTES_KEY,
        )
    address = values.get(OPENCODE_SERVER_URL_KEY, DEFAULT_SERVER_URL).strip()
    parsed = urlsplit(address)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise SettingsValidationError(
            "OpenCode Server URL должен указывать на http://127.0.0.1 или localhost",
            OPENCODE_SERVER_URL_KEY,
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise SettingsValidationError(
            "Некорректный порт OpenCode Server", OPENCODE_SERVER_URL_KEY
        ) from exc
    if port is None:
        raise SettingsValidationError(
            "В OpenCode Server URL необходимо указать порт", OPENCODE_SERVER_URL_KEY
        )


def _configure_opencode(manager: OpenCodeManager, values: Mapping[str, str]) -> None:
    def number(key: str, default: float) -> float:
        return float(values.get(key, "") or default)

    manager.configure(
        server_url=values.get(OPENCODE_SERVER_URL_KEY, DEFAULT_SERVER_URL),
        connect_timeout=number(OPENCODE_CONNECT_TIMEOUT_KEY, 10),
        startup_timeout=number(OPENCODE_STARTUP_TIMEOUT_KEY, 20),
        request_timeout=number(OPENCODE_REQUEST_TIMEOUT_KEY, 120),
        username=values.get(OPENCODE_SERVER_USERNAME_KEY, "opencode"),
        password=values.get(OPENCODE_SERVER_PASSWORD_KEY, ""),
    )
