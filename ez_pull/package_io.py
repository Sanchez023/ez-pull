from __future__ import annotations

import hashlib
import http.server
import os
import re
import tarfile
import tempfile
from email.message import Message
from pathlib import Path
from typing import Any, Optional

from .constants import MAX_PACKAGE_EXPANDED_BYTES, MAX_UPLOAD_BYTES


class PackageUploadError(ValueError):
    """部署包上传失败的可读错误。

    `message` 面向管理端界面提示，`error` 保留原始诊断信息供日志排查；两者都随
    响应返回，避免平台侧只能看到 HTTP 状态码。
    """

    def __init__(self, status: int, code: str, message: str, detail: str = "") -> None:
        super().__init__(detail or message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail or message

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "error": self.detail}


def package_upload_error_from_validation(exc: Exception) -> PackageUploadError:
    """把部署包结构校验异常转换为带可读中文提示的上传错误。"""
    detail = str(exc) or exc.__class__.__name__
    if detail.startswith("package missing "):
        return PackageUploadError(
            400, "PACKAGE_ARCHIVE_INVALID", "部署包缺少 manifest.yaml 或 compose.yaml", detail
        )
    if detail.startswith("manifest app does not match"):
        return PackageUploadError(
            400, "PACKAGE_MANIFEST_MISMATCH", "部署包 manifest 中的 app 与上传的应用名不一致", detail
        )
    if detail.startswith("manifest version does not match"):
        return PackageUploadError(
            400, "PACKAGE_MANIFEST_MISMATCH", "部署包 manifest 中的 version 与上传的版本不一致", detail
        )
    if detail.startswith("manifest architecture does not match"):
        return PackageUploadError(
            400, "PACKAGE_MANIFEST_MISMATCH", "部署包 manifest 中的架构与上传的 CPU 架构不一致", detail
        )
    if detail.startswith("package expanded size exceeds limit"):
        return PackageUploadError(
            413, "PACKAGE_TOO_LARGE", "部署包解压后体积超过上限", detail
        )
    if detail.startswith(("links are not allowed", "unsafe package path")):
        return PackageUploadError(
            400, "PACKAGE_ARCHIVE_INVALID", "部署包包含符号链接或不安全路径", detail
        )
    if detail.startswith(("checksum ", "invalid checksum", "unsafe checksum")):
        return PackageUploadError(
            400, "PACKAGE_ARCHIVE_INVALID", "部署包文件校验失败", detail
        )
    if isinstance(exc, tarfile.TarError):
        return PackageUploadError(
            400, "PACKAGE_ARCHIVE_INVALID", "部署包不是有效的 tar/tar.gz 文件", detail
        )
    return PackageUploadError(400, "PACKAGE_ARCHIVE_INVALID", "部署包格式校验失败", detail)


def normalize_arch(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    aliases = {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64"}
    return aliases.get(str(value).strip().lower(), str(value).strip().lower())


def _manifest_value(text: str, key: str) -> Optional[str]:
    match = re.search(rf"(?m)^\s*{re.escape(key)}\s*:\s*([^#\r\n]+)", text)
    return match.group(1).strip().strip('"\'') if match else None


def _validate_checksum_text(text: str, members: dict[str, tarfile.TarInfo], archive: tarfile.TarFile) -> None:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+[* ](.+)$", line)
        if not match:
            raise ValueError(f"invalid checksum line: {line}")
        expected, relative = match.groups()
        relative = relative.strip()
        if os.path.isabs(relative) or ".." in Path(relative).parts:
            raise ValueError(f"unsafe checksum path: {relative}")
        member = members.get(relative) or members.get(relative.lstrip("./"))
        if not member or not member.isfile():
            raise ValueError(f"checksum target missing: {relative}")
        stream = archive.extractfile(member)
        digest = hashlib.sha256(stream.read()).hexdigest() if stream else ""
        if digest.lower() != expected.lower():
            raise ValueError(f"checksum mismatch: {relative}")


def validate_package_archive(path: Path, expected_app: Optional[str] = None, expected_version: Optional[str] = None, expected_arch: Optional[str] = None) -> dict[str, str]:
    """Validate an archive and return the model hashes declared by its manifest."""
    required = {"manifest.yaml", "compose.yaml"}
    found: set[str] = set()
    members: dict[str, tarfile.TarInfo] = {}
    checksums_text = ""
    with tarfile.open(path, "r:*") as archive:
        root = Path(".").resolve()
        expanded = 0
        manifest_text = ""
        for member in archive.getmembers():
            expanded += max(0, int(member.size or 0))
            if expanded > MAX_PACKAGE_EXPANDED_BYTES:
                raise ValueError("package expanded size exceeds limit")
            if member.issym() or member.islnk():
                raise ValueError(f"links are not allowed in packages: {member.name}")
            target = (root / member.name).resolve()
            if os.path.commonpath([str(root), str(target)]) != str(root):
                raise ValueError(f"unsafe package path: {member.name}")
            name = member.name.lstrip("./")
            members[name] = member
            if name in required:
                found.add(name)
            if name == "manifest.yaml" and member.isfile():
                stream = archive.extractfile(member)
                if stream:
                    manifest_text = stream.read(1024 * 1024).decode("utf-8", errors="strict")
            if name == "checksums.sha256" and member.isfile():
                stream = archive.extractfile(member)
                if stream:
                    checksums_text = stream.read(1024 * 1024).decode("utf-8", errors="strict")
    missing = required - found
    if missing:
        raise ValueError("package missing " + ", ".join(sorted(missing)))
    if expected_app and _manifest_value(manifest_text, "app") and _manifest_value(manifest_text, "app") != expected_app:
        raise ValueError("manifest app does not match upload metadata")
    if expected_version and _manifest_value(manifest_text, "version") and _manifest_value(manifest_text, "version") != expected_version:
        raise ValueError("manifest version does not match upload metadata")
    manifest_arch = normalize_arch(_manifest_value(manifest_text, "arch") or _manifest_value(manifest_text, "architecture"))
    if expected_arch and manifest_arch and manifest_arch != normalize_arch(expected_arch):
        raise ValueError("manifest architecture does not match upload metadata")
    if checksums_text:
        with tarfile.open(path, "r:*") as archive:
            _validate_checksum_text(checksums_text, members, archive)
    return {
        "model_sha256": _manifest_value(manifest_text, "model_sha256") or _manifest_value(manifest_text, "defect_model_sha256") or "",
        "scene_gate_model_sha256": _manifest_value(manifest_text, "scene_gate_model_sha256") or "",
    }


def detect_package_arch(path: Path) -> Optional[str]:
    with tarfile.open(path, "r:*") as archive:
        member = next((item for item in archive.getmembers() if item.name.lstrip("./") == "manifest.yaml" and item.isfile()), None)
        if not member:
            return None
        stream = archive.extractfile(member)
        if not stream:
            return None
        text = stream.read(1024 * 1024).decode("utf-8", errors="strict")
        value = _manifest_value(text, "arch") or _manifest_value(text, "architecture")
        return normalize_arch(value)


class ParsedUpload:
    def __init__(self, stream: Any, filename: str, cleanup_paths: list[str]):
        self.file = stream
        self.filename = filename
        self.cleanup_paths = cleanup_paths

    def cleanup(self) -> None:
        try:
            self.file.close()
        finally:
            for path in self.cleanup_paths:
                Path(path).unlink(missing_ok=True)


def parse_package_upload(handler: http.server.BaseHTTPRequestHandler, include_fields: bool = False):
    length_text = handler.headers.get("Content-Length")
    if not length_text:
        raise PackageUploadError(400, "PACKAGE_UPLOAD_INVALID", "上传请求缺少 Content-Length", "Content-Length is required")
    try:
        length = int(length_text)
    except (TypeError, ValueError) as exc:
        raise PackageUploadError(
            400, "PACKAGE_UPLOAD_INVALID", "Content-Length 不合法", f"invalid Content-Length: {length_text}"
        ) from exc
    if length <= 0:
        raise PackageUploadError(400, "PACKAGE_UPLOAD_INVALID", "上传内容为空", "upload is empty")
    if length > MAX_UPLOAD_BYTES:
        raise PackageUploadError(
            413,
            "PACKAGE_TOO_LARGE",
            f"部署包超过 {MAX_UPLOAD_BYTES // (1024 ** 3)} GiB 上限",
            "upload is too large",
        )
    content_type = handler.headers.get("Content-Type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise PackageUploadError(
            400, "PACKAGE_UPLOAD_INVALID", "上传请求必须使用 multipart/form-data", "multipart/form-data is required"
        )
    header = Message()
    header["Content-Type"] = content_type
    boundary = header.get_param("boundary", header="content-type")
    if not boundary:
        raise PackageUploadError(400, "PACKAGE_UPLOAD_INVALID", "multipart 请求缺少 boundary", "multipart boundary is required")
    delimiter = b"--" + str(boundary).encode("utf-8")
    cleanup_paths: list[str] = []
    raw_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="ez-pull-upload-", suffix=".multipart", delete=False) as raw:
            raw_path = raw.name
            cleanup_paths.append(raw.name)
            remaining = length
            while remaining:
                chunk = handler.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise PackageUploadError(
                        400, "PACKAGE_UPLOAD_INVALID", "上传中断，multipart 数据不完整", "unexpected end of multipart upload"
                    )
                raw.write(chunk)
                remaining -= len(chunk)
        fields: dict[str, str] = {}
        parsed_file: Optional[ParsedUpload] = None
        with open(raw_path, "rb") as raw:
            first = raw.readline().rstrip(b"\r\n")
            if first != delimiter:
                raise PackageUploadError(
                    400, "PACKAGE_UPLOAD_INVALID", "multipart 上传内容格式不正确", "invalid multipart body"
                )
            while True:
                part_headers: dict[str, str] = {}
                while True:
                    line = raw.readline()
                    if not line:
                        raise PackageUploadError(
                            400, "PACKAGE_UPLOAD_INVALID", "multipart 上传内容格式不正确", "invalid multipart headers"
                        )
                    line = line.rstrip(b"\r\n")
                    if not line:
                        break
                    key, sep, value = line.decode("utf-8", "replace").partition(":")
                    if sep:
                        part_headers[key.strip().lower()] = value.strip()
                disposition = Message()
                disposition["Content-Disposition"] = part_headers.get("content-disposition", "")
                name = disposition.get_param("name", header="content-disposition")
                filename = disposition.get_param("filename", header="content-disposition")
                if not name:
                    raise PackageUploadError(
                        400, "PACKAGE_UPLOAD_INVALID", "multipart 字段缺少名称", "multipart field name is required"
                    )
                part_path = None
                part_stream = None
                if filename is not None:
                    part_stream = tempfile.NamedTemporaryFile(prefix="ez-pull-part-", suffix=".upload", delete=False)
                    part_path = part_stream.name
                    cleanup_paths.append(part_path)
                part_value = bytearray()
                while True:
                    line = raw.readline()
                    if not line:
                        raise PackageUploadError(
                            400, "PACKAGE_UPLOAD_INVALID", "上传中断，multipart 数据不完整", "unexpected end of multipart body"
                        )
                    if line.startswith(delimiter):
                        if part_stream is not None:
                            part_stream.flush()
                            part_stream.seek(0, os.SEEK_END)
                            if part_stream.tell() >= 2:
                                part_stream.seek(-2, os.SEEK_END)
                                if part_stream.read(2) == b"\r\n":
                                    part_stream.truncate(part_stream.tell() - 2)
                            part_stream.close()
                            parsed_file = ParsedUpload(open(part_path, "rb"), filename, cleanup_paths.copy())
                        else:
                            if part_value.endswith(b"\r\n"):
                                del part_value[-2:]
                            fields[str(name)] = part_value.decode("utf-8", "replace").strip()
                        closing = line[len(delimiter):].startswith(b"--")
                        if closing:
                            break
                        break
                    if part_stream is not None:
                        part_stream.write(line)
                    else:
                        if len(part_value) <= 1024 * 1024:
                            part_value.extend(line)
                if closing:
                    break
        if parsed_file is None or not parsed_file.filename:
            raise PackageUploadError(
                400, "PACKAGE_UPLOAD_INVALID", "上传请求缺少文件字段 file", "file field is required"
            )
        parsed_file.cleanup_paths = cleanup_paths.copy()
        if include_fields:
            return fields, parsed_file
        return fields.get("app", ""), fields.get("version", ""), fields.get("arch", ""), parsed_file, parsed_file.filename
    except Exception:
        for path in cleanup_paths:
            Path(path).unlink(missing_ok=True)
        raise



def safe_extract(archive: tarfile.TarFile, destination: Path) -> None:
    """Extract a package without allowing paths to escape its staging directory."""
    root = destination.resolve()
    for member in archive.getmembers():
        if member.issym() or member.islnk():
            raise RuntimeError(f"links are not allowed in packages: {member.name}")
        target = (destination / member.name).resolve()
        if os.path.commonpath([str(root), str(target)]) != str(root):
            raise RuntimeError(f"unsafe package path: {member.name}")
    archive.extractall(destination, filter="data")


def validate_extracted_package(directory: Path) -> None:
    manifest = directory / "manifest.yaml"
    compose = directory / "compose.yaml"
    if not manifest.exists() or not compose.exists():
        raise RuntimeError("package requires manifest.yaml and compose.yaml")
    checksums = directory / "checksums.sha256"
    if not checksums.exists():
        return
    for line in checksums.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([0-9a-fA-F]{64})\s+[* ](.+)$", line)
        if not match:
            raise RuntimeError(f"invalid checksum line: {line}")
        expected, relative = match.groups()
        relative = relative.strip()
        if os.path.isabs(relative) or ".." in Path(relative).parts:
            raise RuntimeError(f"unsafe checksum path: {relative}")
        target = (directory / relative).resolve()
        root = directory.resolve()
        if os.path.commonpath([str(root), str(target)]) != str(root) or not target.is_file():
            raise RuntimeError(f"checksum target missing: {relative}")
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest.lower() != expected.lower():
            raise RuntimeError(f"checksum mismatch: {relative}")



