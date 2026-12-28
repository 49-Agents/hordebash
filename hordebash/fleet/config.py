"""Fleet settings: accounts inventory, ports, and client launch commands."""
from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import dataclass, field

from hordebash.fleet.errors import FleetError, INVALID_SETTINGS
from hordebash.paths import STATE_DIR

PROVIDERS = ("claude-code", "codex", "gemini", "deepseek")

SETTINGS_ENV = "HORDEBASH_FLEET_SETTINGS"
DEFAULT_FLEET_DIR = STATE_DIR + "/fleet"
DEFAULT_SETTINGS_FILE = STATE_DIR + "/fleet/settings.json"

DEFAULT_CLIENTS = {
    "claude-code": "claude",
    "codex": "codex",
    "gemini": "agy acp",
    "deepseek": "deep --hordebash",
}

TOP_LEVEL_KEYS = frozenset({"fleet_dir", "db_path", "mcp_port", "web_port", "clients", "accounts", "account_switching"})

# Several logins of one provider let a session move to another login when one hits its usage limit. Check your
# providers' terms before you turn this on; it is off unless the settings say "account_switching": true.
ACCOUNT_SWITCHING_OFF = ("more than one {provider} account is listed; switching between accounts is off. "
                         "Keep one account per provider, or set \"account_switching\": true after checking "
                         "that your provider's terms allow it")
CREDENTIAL_MARKERS = ("token", "secret", "password", "api_key")


def _invalid(message: str) -> FleetError:
    return FleetError(INVALID_SETTINGS, message)


def _is_loopback(host) -> bool:
    if not isinstance(host, str) or not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _has_credential_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in CREDENTIAL_MARKERS)


def _check_credentials(value, where: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _invalid(f"{where}: keys must be strings")
            if _has_credential_marker(key):
                raise _invalid(f"{where}: credential-like key; accounts carry only home paths")
            _check_credentials(item, f"{where}.{key}")
    elif isinstance(value, list):
        for item in value:
            _check_credentials(item, where)
    elif isinstance(value, str):
        if _has_credential_marker(value):
            raise _invalid(f"{where}: credential-like value; accounts carry only home paths")


def _realpath(path: str) -> str:
    return os.path.realpath(os.path.expanduser(path))


@dataclass(frozen=True)
class Account:
    ref: str
    alias: str
    provider: str
    home: str | None
    selector: str | None
    order: int
    models: tuple[str, ...]

    def __post_init__(self):
        for field_name in ("ref", "alias", "provider", "home", "selector"):
            value = getattr(self, field_name)
            if value is not None and isinstance(value, str) and _has_credential_marker(value):
                raise _invalid("account field looks like a credential; accounts carry only home paths")
        if isinstance(self.models, tuple):
            for model in self.models:
                if isinstance(model, str) and _has_credential_marker(model):
                    raise _invalid("account field looks like a credential; accounts carry only home paths")
        if self.provider not in PROVIDERS:
            raise _invalid(f"unknown provider: {self.provider!r}")
        if not isinstance(self.ref, str) or not self.ref.strip():
            raise _invalid("account ref must be a non-empty string")
        if not isinstance(self.alias, str) or not self.alias.strip():
            raise _invalid("account alias must be a non-empty string")
        if self.home is None and self.selector is None:
            raise _invalid("account needs a home or a selector")
        if self.home is not None and (not isinstance(self.home, str) or not self.home.strip()):
            raise _invalid("account home must be a non-empty string")
        if self.selector is not None and (not isinstance(self.selector, str) or not self.selector.strip()):
            raise _invalid("account selector must be a non-empty string")
        if type(self.order) is not int:
            raise _invalid("account order must be an integer")
        if not isinstance(self.models, tuple):
            raise _invalid("account models must be a tuple of strings")
        for model in self.models:
            if not isinstance(model, str) or not model.strip():
                raise _invalid("account models must be non-empty strings")


@dataclass(frozen=True)
class FleetSettings:
    fleet_dir: str
    db_path: str
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 2151
    web_host: str = "127.0.0.1"
    web_port: int = 2150
    clients: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CLIENTS))
    accounts: tuple[Account, ...] = ()

    def __post_init__(self):
        if not isinstance(self.fleet_dir, str) or not self.fleet_dir.strip():
            raise _invalid("fleet_dir must be a non-empty string")
        if not isinstance(self.db_path, str) or not self.db_path.strip():
            raise _invalid("db_path must be a non-empty string")
        if not _is_loopback(self.mcp_host):
            raise _invalid("mcp_host must be a loopback address")
        if not _is_loopback(self.web_host):
            raise _invalid("web_host must be a loopback address")
        for name, port in (("mcp_port", self.mcp_port), ("web_port", self.web_port)):
            if type(port) is not int or not 1 <= port <= 65535:
                raise _invalid(f"{name} must be an integer port number")
        if self.mcp_port == self.web_port:
            raise _invalid("mcp_port and web_port must differ")
        if not isinstance(self.clients, dict):
            raise _invalid("clients must be an object of command strings")
        for name, command in self.clients.items():
            if not isinstance(name, str) or not name.strip():
                raise _invalid("client names must be non-empty strings")
            if not isinstance(command, str) or not command.strip():
                raise _invalid(f"client {name!r} must be a non-empty command string")
        if not isinstance(self.accounts, tuple):
            raise _invalid("accounts must be a tuple of Account")
        for value in (self.fleet_dir, self.db_path, *self.clients.keys(), *self.clients.values()):
            if _has_credential_marker(value):
                raise _invalid("settings value looks like a credential; accounts carry only home paths")
        refs: dict[str, int] = {}
        homes: dict[tuple[str, str], int] = {}
        selectors: dict[tuple[str, str], int] = {}
        for index, account in enumerate(self.accounts):
            if not isinstance(account, Account):
                raise _invalid("accounts must contain Account entries")
            if account.ref in refs:
                raise _invalid(f"duplicate account ref: {account.ref!r}")
            refs[account.ref] = index
            if account.home is not None:
                key = (account.provider, _realpath(account.home))
                if key in homes:
                    raise _invalid(
                        f"accounts {self.accounts[homes[key]].ref!r} and {account.ref!r} share a login home "
                        f"for provider {account.provider!r}")
                homes[key] = index
            if account.selector is not None:
                key = (account.provider, account.selector)
                if key in selectors:
                    raise _invalid(
                        f"accounts {self.accounts[selectors[key]].ref!r} and {account.ref!r} share a selector "
                        f"for provider {account.provider!r}")
                selectors[key] = index


def _str_setting(raw: dict, key: str) -> str:
    value = raw[key]
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{key} must be a non-empty string")
    return value


def _port_setting(raw: dict, key: str, default: int) -> int:
    if key not in raw:
        return default
    value = raw[key]
    if type(value) is not int or not 1 <= value <= 65535:
        raise _invalid(f"{key} must be an integer port number")
    return value


def _parse_clients(raw: dict) -> dict[str, str]:
    clients = dict(DEFAULT_CLIENTS)
    if "clients" not in raw:
        return clients
    value = raw["clients"]
    if not isinstance(value, dict):
        raise _invalid("clients must be an object of command strings")
    for name, command in value.items():
        if not isinstance(name, str) or not name.strip():
            raise _invalid("client names must be non-empty strings")
        if not isinstance(command, str) or not command.strip():
            raise _invalid(f"client {name!r} must be a non-empty command string")
        clients[name] = command
    return clients


def _parse_account(item, index: int) -> Account:
    if not isinstance(item, dict):
        raise _invalid(f"account {index} must be an object")
    for required in ("ref", "alias", "provider"):
        if required not in item:
            raise _invalid(f"account {index} is missing {required}")
        if not isinstance(item[required], str) or not item[required].strip():
            raise _invalid(f"account {index} {required} must be a non-empty string")
    provider = item["provider"]
    if provider not in PROVIDERS:
        raise _invalid(f"unknown provider: {provider!r}")
    home = item.get("home")
    if home is not None:
        if not isinstance(home, str) or not home.strip():
            raise _invalid(f"account {index} home must be a non-empty string")
        home = os.path.expanduser(home)
    selector = item.get("selector")
    if selector is not None and (not isinstance(selector, str) or not selector.strip()):
        raise _invalid(f"account {index} selector must be a non-empty string")
    order = item.get("order", index)
    if type(order) is not int:
        raise _invalid(f"account {index} order must be an integer")
    models = item.get("models", [])
    if not isinstance(models, list):
        raise _invalid(f"account {index} models must be a list")
    for model in models:
        if not isinstance(model, str) or not model.strip():
            raise _invalid(f"account {index} models must be non-empty strings")
    return Account(
        ref=item["ref"],
        alias=item["alias"],
        provider=provider,
        home=home,
        selector=selector,
        order=order,
        models=tuple(models),
    )


def default_settings() -> FleetSettings:
    fleet_dir = os.path.expanduser(DEFAULT_FLEET_DIR)
    return FleetSettings(fleet_dir=fleet_dir, db_path=os.path.join(fleet_dir, "fleet.sqlite3"))


def settings_path(path: str | None = None) -> str:
    if path is not None:
        return os.path.expanduser(path)
    override = os.environ.get(SETTINGS_ENV)
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser(DEFAULT_SETTINGS_FILE)


def load_settings(path: str | None = None) -> FleetSettings:
    """Load fleet settings from JSON, or return defaults when the file is missing.

    Reads only the settings file; legacy Hordebash files and environment variables are never consulted.
    """
    source = settings_path(path)
    if not os.path.exists(source):
        return default_settings()
    if not os.path.isfile(source):
        raise _invalid("fleet settings path is not a regular file")
    try:
        with open(source, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as error:
        raise _invalid(f"cannot read fleet settings: {error.__class__.__name__}") from error
    if not isinstance(raw, dict):
        raise _invalid("fleet settings must be a JSON object")
    _check_credentials(raw, "settings")
    unknown = set(raw) - TOP_LEVEL_KEYS
    if unknown:
        raise _invalid(f"unknown settings keys: {sorted(unknown)}")
    fleet_dir = os.path.expanduser(_str_setting(raw, "fleet_dir")) if "fleet_dir" in raw else os.path.expanduser(
        DEFAULT_FLEET_DIR)
    db_path = (os.path.expanduser(_str_setting(raw, "db_path")) if "db_path" in raw
               else os.path.join(fleet_dir, "fleet.sqlite3"))
    mcp_port = _port_setting(raw, "mcp_port", 2151)
    web_port = _port_setting(raw, "web_port", 2150)
    clients = _parse_clients(raw)
    accounts_raw = raw.get("accounts", [])
    if not isinstance(accounts_raw, list):
        raise _invalid("accounts must be a list")
    accounts = tuple(_parse_account(item, index) for index, item in enumerate(accounts_raw))
    switching = raw.get("account_switching", False)
    if type(switching) is not bool:
        raise _invalid("account_switching must be true or false")
    if not switching:
        for provider in PROVIDERS:
            if sum(1 for account in accounts if account.provider == provider) > 1:
                raise _invalid(ACCOUNT_SWITCHING_OFF.format(provider=provider))
    return FleetSettings(
        fleet_dir=fleet_dir,
        db_path=db_path,
        mcp_port=mcp_port,
        web_port=web_port,
        clients=clients,
        accounts=accounts,
    )


def accounts_for(settings: FleetSettings, provider: str) -> list[Account]:
    """Accounts of one provider in configured order, ties broken by ref."""
    return sorted((account for account in settings.accounts if account.provider == provider),
                  key=lambda account: (account.order, account.ref))
