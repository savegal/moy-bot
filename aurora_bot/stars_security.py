"""Secret storage and redaction helpers for separate Telegram Stars receiver bots."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import secrets
import stat

from aiogram.utils.token import TokenValidationError, validate_token

log = logging.getLogger(__name__)

_BOT_TOKEN_RE = re.compile(r'(?:(\bbot)|(?<!\w))(\d{5,16}:[A-Za-z0-9_-]{20,})\b', re.IGNORECASE)


class VaultError(RuntimeError):
    """Raised when receiver tokens cannot be encrypted or decrypted safely."""


class VaultUnavailable(VaultError):
    """Raised when cryptography or encryption key is missing/invalid."""


class VaultDecryptError(VaultError):
    """Raised when a stored ciphertext does not match the configured encryption key."""


@dataclass(frozen=True)
class VaultStatus:
    ok: bool
    code: str
    source: str
    message: str


def _import_fernet():
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        return None, None
    return Fernet, InvalidToken


def generate_webhook_secret() -> str:
    """Return a Telegram-compatible secret token (URL-safe, 43 chars)."""
    return secrets.token_urlsafe(32)


def extract_bot_id(token: str) -> int:
    """Validate a BotFather token and return its numeric Telegram bot ID."""
    cleaned = (token or '').strip()
    try:
        validate_token(cleaned)
    except TokenValidationError:
        raise ValueError('Неверный формат токена BotFather.') from None
    bot_id_str, _, _ = cleaned.partition(':')
    bot_id = int(bot_id_str)
    if not 0 < bot_id < 2 ** 52:
        raise ValueError('Неверный ID бота в токене.')
    return bot_id


def extract_bot_tokens(raw_text: str, *, limit: int = 10) -> list[str]:
    """Extract unique valid BotFather tokens from pasted lists or forwarded @BotFather messages."""
    found: list[str] = []
    seen_ids: set[int] = set()
    for match in _BOT_TOKEN_RE.finditer(raw_text or ''):
        candidate = match.group(2).strip()
        try:
            bot_id = extract_bot_id(candidate)
        except ValueError:
            continue
        if bot_id in seen_ids:
            continue
        seen_ids.add(bot_id)
        found.append(candidate)
        if len(found) >= limit:
            break
    return found


def mask_bot_token(token: str) -> str:
    """Return a non-secret display representation of a bot token."""
    cleaned = (token or '').strip()
    if ':' not in cleaned:
        return '••••'
    bot_id, _, _ = cleaned.partition(':')
    if bot_id.isdigit():
        return f'{bot_id}:••••'
    return '••••'


def redact_secrets(text: object, *extra_secrets: str) -> str:
    """Remove bot tokens and explicit secrets from error strings and logs."""
    result = str(text or '')
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            result = result.replace(secret, '***')
    return _BOT_TOKEN_RE.sub(lambda m: f"{m.group(1) or ''}{mask_bot_token(m.group(2))}", result)


def resolve_encryption_key(env_key: str = '', key_file: str = '') -> tuple[str, str, str]:
    """Return (key, source, error_code) without generating or rotating any key."""
    direct = (env_key or '').strip()
    if direct:
        return direct, 'STARS_BOT_KEY', ''
    file_path = (key_file or '').strip()
    if not file_path:
        return '', '', 'missing_key'
    path = Path(file_path).expanduser()
    if not path.is_file():
        return '', 'STARS_BOT_KEY_FILE', 'key_file_missing'
    try:
        if os.name != 'nt':
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                log.warning(
                    'STARS_BOT_KEY_FILE %s has overly permissive mode %o; run chmod 600',
                    path, mode,
                )
        key = path.read_text(encoding='utf-8').strip()
    except OSError:
        return '', 'STARS_BOT_KEY_FILE', 'key_file_unreadable'
    if not key:
        return '', 'STARS_BOT_KEY_FILE', 'missing_key'
    return key, 'STARS_BOT_KEY_FILE', ''


def check_vault_status(env_key: str = '', key_file: str = '') -> VaultStatus:
    """Return safe diagnostics about encryption availability without leaking key material."""
    fernet_cls, _ = _import_fernet()
    if fernet_cls is None:
        return VaultStatus(
            ok=False,
            code='missing_package',
            source='',
            message='Не установлен пакет cryptography. Выполни: pip install -r requirements.txt',
        )
    key, source, error_code = resolve_encryption_key(env_key, key_file)
    if error_code == 'key_file_missing':
        return VaultStatus(
            ok=False,
            code='key_file_missing',
            source=source,
            message='Файл из STARS_BOT_KEY_FILE не найден. Проверь путь и резервную копию ключа.',
        )
    if error_code == 'key_file_unreadable':
        return VaultStatus(
            ok=False,
            code='key_file_unreadable',
            source=source,
            message='Нет доступа к файлу из STARS_BOT_KEY_FILE. Проверь права доступа.',
        )
    if not key:
        return VaultStatus(
            ok=False,
            code='missing_key',
            source='',
            message='Не задан STARS_BOT_KEY (или STARS_BOT_KEY_FILE) в окружении/.env.',
        )
    try:
        fernet_cls(key.encode('utf-8'))
    except (ValueError, TypeError):
        return VaultStatus(
            ok=False,
            code='invalid_key',
            source=source,
            message=f'Некорректный ключ Fernet в {source}. Не заменяй рабочий ключ без миграции токенов.',
        )
    return VaultStatus(ok=True, code='ok', source=source, message='Шифрование токенов активно.')


class TokenVault:
    """Fernet wrapper for encrypting/decrypting receiver bot tokens stored in SQLite."""

    def __init__(self, encryption_key: str):
        fernet_cls, invalid_token_cls = _import_fernet()
        if fernet_cls is None:
            raise VaultUnavailable('Не установлен пакет cryptography. Выполни: pip install -r requirements.txt')
        cleaned = (encryption_key or '').strip()
        if not cleaned:
            raise VaultUnavailable('Не задан STARS_BOT_KEY (или STARS_BOT_KEY_FILE).')
        try:
            self._cipher = fernet_cls(cleaned.encode('utf-8'))
        except (ValueError, TypeError):
            raise VaultUnavailable('Некорректный ключ Fernet в STARS_BOT_KEY.') from None
        self._invalid_token = invalid_token_cls

    @classmethod
    def from_config(cls, env_key: str = '', key_file: str = '') -> 'TokenVault':
        status = check_vault_status(env_key, key_file)
        if not status.ok:
            raise VaultUnavailable(status.message)
        key, _, _ = resolve_encryption_key(env_key, key_file)
        return cls(key)

    def encrypt(self, token: str) -> str:
        cleaned = (token or '').strip()
        if not cleaned:
            raise ValueError('Пустой токен нельзя зашифровать.')
        return self._cipher.encrypt(cleaned.encode('utf-8')).decode('ascii')

    def decrypt(self, encrypted: str) -> str:
        if not encrypted:
            raise VaultDecryptError('В записи кассы отсутствует зашифрованный токен.')
        try:
            return self._cipher.decrypt(encrypted.encode('ascii')).decode('utf-8')
        except (self._invalid_token, ValueError, UnicodeError):
            raise VaultDecryptError(
                'Не удалось расшифровать токен кассы. Проверь, что STARS_BOT_KEY не был изменён или потерян.'
            ) from None
