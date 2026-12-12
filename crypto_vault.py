import os
import threading
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

_ENCRYPTED_PREFIX = "enc::"
_WRAPPED_KEY_SEPARATOR = "::wrap::"
_MASTER_KEY_PATH = Path(__file__).resolve().parent / "instance" / "master.key"
_MASTER_KEY_LOCK = threading.Lock()


def _master_key() -> bytes:
    configured_key = os.getenv("MASTER_WRAP_KEY", "").strip()
    if configured_key:
        try:
            key = configured_key.encode("ascii")
            Fernet(key)
        except (ValueError, UnicodeEncodeError) as exc:
            raise RuntimeError("MASTER_WRAP_KEY must be a valid Fernet key.") from exc
        return key

    with _MASTER_KEY_LOCK:
        try:
            key = _MASTER_KEY_PATH.read_bytes().strip()
        except FileNotFoundError:
            _MASTER_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
            generated_key = Fernet.generate_key()
            try:
                with _MASTER_KEY_PATH.open("xb") as key_file:
                    key_file.write(generated_key)
                key = generated_key
            except FileExistsError:
                key = _MASTER_KEY_PATH.read_bytes().strip()

    try:
        Fernet(key)
    except ValueError as exc:
        raise RuntimeError("The instance Fernet master key is invalid.") from exc
    return key


def is_encrypted_field(value: object) -> bool:
    return isinstance(value, str) and value.startswith(_ENCRYPTED_PREFIX)


def has_wrapped_key(value: object) -> bool:
    return is_encrypted_field(value) and _WRAPPED_KEY_SEPARATOR in value


def encrypt_field(value: str) -> str:
    """Encrypt a value with a fresh random data key wrapped by the instance key."""
    if not value:
        return ""
    data_key = Fernet.generate_key()
    encrypted_value = Fernet(data_key).encrypt(value.encode("utf-8")).decode("ascii")
    wrapped_key = Fernet(_master_key()).encrypt(data_key).decode("ascii")
    return f"{_ENCRYPTED_PREFIX}{encrypted_value}{_WRAPPED_KEY_SEPARATOR}wrap::{wrapped_key}"


def decrypt_field(value: str) -> str:
    """Decrypt a wrapped Fernet envelope, passing through legacy plaintext values."""
    if not is_encrypted_field(value):
        return value

    envelope = value[len(_ENCRYPTED_PREFIX):]
    if _WRAPPED_KEY_SEPARATOR not in envelope:
        raise ValueError("Encrypted field is missing its wrapped data key.")
    encrypted_value, wrapped_key_value = envelope.split(_WRAPPED_KEY_SEPARATOR, 1)
    if not encrypted_value or not wrapped_key_value.startswith("wrap::"):
        raise ValueError("Encrypted field envelope is malformed.")

    wrapped_key = wrapped_key_value[len("wrap::"):].encode("ascii")
    try:
        data_key = Fernet(_master_key()).decrypt(wrapped_key)
        plaintext = Fernet(data_key).decrypt(encrypted_value.encode("ascii"))
    except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Encrypted field could not be authenticated.") from exc
    return plaintext.decode("utf-8")
