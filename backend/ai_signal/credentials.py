"""Private, versioned credential records shared by the local CLI and workbench."""
import base64
import json
import os
import re
import stat
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .brief import utc_text
from .collection_settings import SettingsError, conflict
from .publication_files import PublicationBusy, publication_lock


SERVICES = ("github", "deepseek")
CHECK_RESULTS = {"ok", "auth", "rate_limit", "unavailable", "invalid_response"}


class CredentialStorageError(SettingsError):
    def __init__(self):
        super().__init__("凭据存储不可读。请检查运行账户和私有目录权限。", code="credential_storage", status=503)


@dataclass(frozen=True)
class Credential:
    value: str | None = field(default=None, repr=False)
    version: int = 0
    status: str | None = None
    checked_at: str | None = None
    active_check: str | None = None

    def public(self):
        return {"configured": self.value is not None, "version": self.version,
                "status": self.status, "checked_at": self.checked_at}


def contains_secret(value, secret):
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(contains_secret(key, secret) or contains_secret(item, secret) for key, item in value.items())
    if isinstance(value, list):
        return any(contains_secret(item, secret) for item in value)
    return False


def validate_secret(value):
    if not re.fullmatch(r"[!-~]{1,512}", value):
        raise SettingsError("请输入有效的凭据。", code="credential_format")
    return value


def _windows_sid():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    return win32security.GetTokenInformation(token, win32security.TokenUser)[0]


def _validate_private(path, *, directory):
    info = path.lstat()
    if (info.st_mode & 0o170000) != (stat.S_IFDIR if directory else stat.S_IFREG):
        raise CredentialStorageError()
    if os.name != "nt":
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CredentialStorageError()
        return
    import win32security

    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise CredentialStorageError()
    flags = win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, flags)
    owner = _windows_sid()
    acl = descriptor.GetSecurityDescriptorDacl()
    if descriptor.GetSecurityDescriptorOwner() != owner or acl is None or acl.GetAceCount() != 1:
        raise CredentialStorageError()
    ace = acl.GetAce(0)
    if ace[0][0] != win32security.ACCESS_ALLOWED_ACE_TYPE or ace[2] != owner:
        raise CredentialStorageError()


def _private_directory(path, *, create):
    if create:
        try:
            if os.name == "nt":
                import pywintypes
                import win32file
                import win32security

                sid = win32security.ConvertSidToStringSid(_windows_sid())
                attributes = pywintypes.SECURITY_ATTRIBUTES()
                attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                    f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1)
                try:
                    win32file.CreateDirectory(str(path), attributes)
                except pywintypes.error as error:
                    if error.winerror != 183:
                        raise
            else:
                path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    _validate_private(path, directory=True)


def _posix_key(*, create):
    from cryptography.fernet import Fernet

    state = Path.home() / ".local" / "state" / "ai-signal"
    if create:
        state.parent.mkdir(parents=True, exist_ok=True)
    _private_directory(state, create=create)
    path = state / "credential-master.key"
    if create and not path.exists():
        temporary = None
        try:
            with NamedTemporaryFile(dir=state, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    _validate_private(path, directory=False)
    return Fernet(path.read_bytes())


class CredentialStore:
    def __init__(self, db_path, identity, service):
        if service not in SERVICES or not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise CredentialStorageError()
        path = Path(db_path).resolve()
        self.directories = [path.parent / "credentials", path.parent / "credentials" / path.name]
        self.path = self.directories[-1] / f"{service}.json"
        self.context = f"{identity}:{service}".encode("ascii")

    def _directory(self, *, create):
        for path in self.directories:
            _private_directory(path, create=create)

    def _protect(self, secret):
        if os.name == "nt":
            import win32crypt

            data = win32crypt.CryptProtectData(secret.encode(), "AI-Signal", self.context, None, None, 1)
        else:
            data = _posix_key(create=True).encrypt(self.context + b":" + secret.encode())
        return base64.b64encode(data).decode("ascii")

    def _unprotect(self, secret):
        data = base64.b64decode(secret, validate=True)
        if os.name == "nt":
            import win32crypt

            _, value = win32crypt.CryptUnprotectData(data, self.context, None, None, 1)
        else:
            prefix = self.context + b":"
            value = _posix_key(create=False).decrypt(data)
            if not value.startswith(prefix):
                raise CredentialStorageError()
            value = value[len(prefix):]
        return validate_secret(value.decode("ascii"))

    def _read(self):
        try:
            self._directory(create=False)
        except FileNotFoundError:
            return Credential(), None
        try:
            _validate_private(self.path, directory=False)
        except FileNotFoundError:
            return Credential(), None
        raw = json.loads(self.path.read_bytes())
        if (raw["owner"] != self.context.decode("ascii") or type(raw["version"]) is not int
                or raw["version"] < 0 or raw["status"] not in CHECK_RESULTS | {None}
                or (raw["checked_at"] is not None and utc_text(datetime.fromisoformat(raw["checked_at"])) != raw["checked_at"])
                or (raw["active_check"] is not None and not re.fullmatch(r"[0-9a-f]{32}", raw["active_check"]))):
            raise CredentialStorageError()
        encrypted = raw["encrypted"]
        value = self._unprotect(encrypted) if encrypted is not None else None
        return Credential(value, raw["version"], raw["status"], raw["checked_at"], raw["active_check"]), encrypted

    def read(self):
        try:
            return self._read()[0]
        except Exception:
            raise CredentialStorageError() from None

    def _write(self, record, encrypted):
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                _validate_private(temporary, directory=False)
                json.dump({"owner": self.context.decode("ascii"), **record.public(), "encrypted": encrypted,
                           "active_check": record.active_check}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _update(self, version, change):
        try:
            self._directory(create=True)
            lock = self.path.with_name(".settings.lock")
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            _validate_private(lock, directory=False)
            with publication_lock(lock):
                current, encrypted = self._read()
                if current.version != version:
                    raise conflict()
                record, encrypted = change(current, encrypted)
                self._write(record, encrypted)
                return record
        except PublicationBusy:
            raise conflict() from None
        except SettingsError:
            raise
        except Exception:
            raise CredentialStorageError() from None

    def save(self, version, value):
        value = validate_secret(value)
        return self._update(version, lambda *_: (
            Credential(value, version + 1, "ok", utc_text(datetime.now(UTC))), self._protect(value)))

    def clear(self, version):
        return self._update(version, lambda *_: (Credential(version=version + 1), None))

    def begin_check(self, version, *, allow_anonymous):
        def begin(current, encrypted):
            if not current.value and not allow_anonymous:
                raise SettingsError("请先填写 API Key。", code="credential_missing")
            return replace(current, active_check=uuid4().hex), encrypted

        return self._update(version, begin)

    def finish_check(self, version, marker, status):
        def finish(current, encrypted):
            if current.active_check != marker:
                raise conflict()
            return replace(current, active_check=None, status=status, checked_at=utc_text(datetime.now(UTC))), encrypted

        return self._update(version, finish)
