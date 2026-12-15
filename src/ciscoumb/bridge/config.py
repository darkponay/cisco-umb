"""Configuration from environment variables.

Secrets can be given as NAME or as NAME_FILE pointing at a file, so they can
live in a mode 600 file or a Docker secret instead of the environment.
"""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    cuc_url: str
    cuc_user: str
    cuc_password: str
    stalwart_url: str
    stalwart_api_key: str
    voicemail_address: str
    cuc_ca_file: str = ""
    stalwart_ca_file: str = ""
    cuc_verify_tls: bool = True
    stalwart_verify_tls: bool = True
    sync_users: tuple[str, ...] = ()
    user_map: dict | None = None
    default_domain: str = ""
    db_path: str = "/data/bridge.sqlite3"
    listen_host: str = "0.0.0.0"
    listen_port: int = 8787
    poll_seconds: int = 10
    cuc_poll_seconds: int = 60
    user_refresh_seconds: int = 600
    missing_passes: int = 2
    audio_format: str = "pcm16"
    language: str = "fr"
    decoy_private: bool = True
    hook_token: str = ""
    cuni_callback_url: str = ""
    cuni_secret: str = ""
    cuni_renew_hours: int = 24
    cuni_lifetime_hours: int = 168
    log_level: str = "INFO"

    def address_for(self, alias: str, email: str) -> str:
        """The Stalwart address of a Unity Connection user."""
        alias = alias.lower()
        return (self.user_map or {}).get(alias) or email or f"{alias}@{self.default_domain}"

    @property
    def voicemail_local(self) -> str:
        return self.voicemail_address.partition("@")[0].lower()

    @property
    def voicemail_domain(self) -> str:
        return self.voicemail_address.partition("@")[2].lower()


def _secret(env: dict, name: str, required: bool = True) -> str:
    path = env.get(f"{name}_FILE", "")
    if path and not required and not os.path.exists(path):
        return ""
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError as err:
            raise ConfigError(f"cannot read {name}_FILE: {err.strerror}") from err
        except UnicodeDecodeError:
            raise ConfigError(f"{name}_FILE must be UTF-8") from None
    else:
        value = env.get(name, "").strip()
    if required and not value:
        raise ConfigError(f"{name} or {name}_FILE is required")
    if "\n" in value or "\r" in value:
        # An HTTP library would refuse this header and quote the value in its error.
        raise ConfigError(f"{name} must be a single line")
    return value


def _ca_file(env: dict, name: str) -> str:
    path = env.get(name, "").strip()
    if path:
        try:
            ssl.create_default_context(cafile=path)
        except (OSError, ssl.SSLError) as err:
            raise ConfigError(f"{name} cannot be used: {err}") from err
    return path


def _required(env: dict, name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _bool(env: dict, name: str, default: bool) -> bool:
    value = env.get(name, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false")


def _int(env: dict, name: str, default: int, minimum: int = 1) -> int:
    value = env.get(name, "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError as err:
        raise ConfigError(f"{name} must be a number") from err
    if number < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    return number


def _list(env: dict, name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in env.get(name, "").split(",") if item.strip())


def _map(env: dict, name: str) -> dict:
    result = {}
    for item in _list(env, name):
        alias, separator, address = item.partition("=")
        if not separator or not alias.strip() or "@" not in address:
            raise ConfigError(f"{name} entries must look like alias=user@domain")
        result[alias.strip().lower()] = address.strip().lower()
    return result


def _choice(env: dict, name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = env.get(name, "").strip().lower() or default
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {', '.join(allowed)}")
    return value


def load_config(env: dict) -> Config:
    voicemail_address = _required(env, "VOICEMAIL_ADDRESS").lower()
    if "@" not in voicemail_address:
        raise ConfigError("VOICEMAIL_ADDRESS must be an email address")
    cuni_callback_url = env.get("CUNI_CALLBACK_URL", "").strip()
    return Config(
        cuc_url=_required(env, "CUC_URL").rstrip("/"),
        cuc_user=_required(env, "CUC_USER"),
        cuc_password=_secret(env, "CUC_PASSWORD"),
        stalwart_url=_required(env, "STALWART_URL").rstrip("/"),
        stalwart_api_key=_secret(env, "STALWART_API_KEY"),
        voicemail_address=voicemail_address,
        cuc_ca_file=_ca_file(env, "CUC_CA_FILE"),
        stalwart_ca_file=_ca_file(env, "STALWART_CA_FILE"),
        cuc_verify_tls=_bool(env, "CUC_VERIFY_TLS", True),
        stalwart_verify_tls=_bool(env, "STALWART_VERIFY_TLS", True),
        sync_users=tuple(alias.lower() for alias in _list(env, "SYNC_USERS")),
        user_map=_map(env, "USER_MAP"),
        default_domain=env.get("DEFAULT_DOMAIN", "").strip().lower()
        or voicemail_address.partition("@")[2],
        db_path=env.get("DB_PATH", "").strip() or "/data/bridge.sqlite3",
        listen_host=env.get("LISTEN_HOST", "").strip() or "0.0.0.0",
        listen_port=_int(env, "LISTEN_PORT", 8787),
        poll_seconds=_int(env, "POLL_SECONDS", 10),
        cuc_poll_seconds=_int(env, "CUC_POLL_SECONDS", 60),
        user_refresh_seconds=_int(env, "USER_REFRESH_SECONDS", 600),
        missing_passes=_int(env, "MISSING_PASSES", 2),
        audio_format=_choice(env, "AUDIO_FORMAT", "pcm16", ("pcm16", "original")),
        language=_choice(env, "LANGUAGE", "fr", ("fr", "en")),
        decoy_private=_bool(env, "DECOY_PRIVATE", True),
        hook_token=_secret(env, "HOOK_TOKEN", required=False),
        cuni_callback_url=cuni_callback_url,
        cuni_secret=_secret(env, "CUNI_SECRET", required=bool(cuni_callback_url)),
        cuni_renew_hours=_int(env, "CUNI_RENEW_HOURS", 24),
        cuni_lifetime_hours=_int(env, "CUNI_LIFETIME_HOURS", 168),
        log_level=env.get("LOG_LEVEL", "").strip().upper() or "INFO",
    )
