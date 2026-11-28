"""Explicit HTTPS-proxy deployment for the workbench."""
import base64
import logging
import os
import re
import stat

from waitress import serve

from .auth import Auth, AuthError, private_key
from .draft_workflow import DraftWorkflow
from .workbench import create_app


def public_app(db, output, auth_db, totp_key_file, session_key_file, host):
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}", host):
        raise AuthError("请配置单一管理域名，不带协议或端口。")
    published = output.resolve().parent
    files = tuple(path.resolve() for path in (db, auth_db, totp_key_file, session_key_file))
    if len(set(files)) != len(files) or any(path.is_relative_to(published) for path in files):
        raise AuthError("运行库、认证库和密钥需要各自独立的文件，位于公开目录之外。")
    seed_key = private_key(totp_key_file)
    signing_key = private_key(session_key_file)
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}=?", signing_key):
        raise AuthError("需要独立生成的 32 字节 URL-safe Base64 会话签名密钥。")
    if base64.urlsafe_b64decode(signing_key.rstrip(b"=") + b"=") == base64.urlsafe_b64decode(seed_key):
        raise AuthError("会话签名与验证器加密密钥必须分别生成。")
    auth = Auth(auth_db, seed_key)
    return create_app(DraftWorkflow(db, output), auth=auth, public_host=host,
                      signing_key=signing_key.decode("ascii"))


def serve_public(db, output, auth_db, totp_key_file, session_key_file, host, unix_socket):
    if os.name != "posix" or not unix_socket.is_absolute():
        raise AuthError("公网工作台需要 Linux 上的私有 Unix socket 绝对路径。")
    info = unix_socket.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o027 or unix_socket.parent.resolve().is_relative_to(output.resolve().parent)):
        raise AuthError("socket 目录须归运行账户所有，仅给代理组访问。")
    app = public_app(db, output, auth_db, totp_key_file, session_key_file, host)
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("ai_signal.auth").setLevel(logging.INFO)
    with app.extensions["workbench_worker"]:
        serve(app, unix_socket=str(unix_socket), unix_socket_perms="660", threads=6,
              trusted_proxy="localhost", trusted_proxy_count=1,
              trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"},
              clear_untrusted_proxy_headers=True, max_request_body_size=8192,
              max_request_header_size=16384, expose_tracebacks=False)
