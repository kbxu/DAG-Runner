"""Git branch inspection, fast-forward update, and code bundle packaging helpers."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from . import __version__
from .version import compare_versions


class UpdateError(RuntimeError):
    pass


# Managed code paths included in update/deployment bundles and replaced on apply.
# Runtime state (var/config.yaml, var/satellite.yaml, var/*.db, var/logs,
# var/locks, var/updates, var/start.*, var/stop.*, workflows/, .git/) is never
# packaged or touched.
MANAGED_DIRS: tuple[str, ...] = (
    "dagrunner",
    "var/examples",
    "templates",
    "demo",
)

MANAGED_FILES: tuple[str, ...] = (
    "run_server.py",
    "run_satellite.py",
    "run_tee.py",
    "requirements.txt",
    "pyproject.toml",
    "README.md",
    "README.en.md",
    "LICENSE",
)

BUNDLE_MANIFEST = "bundle-manifest.json"

_IGNORED_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}
_IGNORED_SUFFIXES = (".pyc", ".pyo")
_VERSION_ASSIGN_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')


def _git(root: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        timeout=timeout,
        check=False,
        **kwargs,
    )


def _is_git_clone(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    try:
        result = _git(root, "rev-parse", "--is-inside-work-tree", timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == "true"


def _remote_web_url(raw_url: str) -> str:
    """Convert a git remote URL (SSH or HTTPS) to a browser-openable repo URL."""
    url = str(raw_url or "").strip()
    if not url:
        return ""
    # git@github.com:owner/repo.git -> https://github.com/owner/repo
    scp = re.match(r"^(?:[^@]+@)?([A-Za-z0-9._-]+):(.+)$", url)
    if scp and "://" not in url:
        host, path = scp.group(1), scp.group(2).lstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return f"https://{host}/{path.rstrip('/')}"
    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https", "ssh", "git"):
        scheme = "http" if parsed.scheme == "http" else "https"
        host = parsed.hostname or ""
        if not host:
            return ""
        netloc = f"{host}:{parsed.port}" if parsed.port and parsed.scheme in ("http", "https") else host
        path = parsed.path.rstrip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return urlunsplit((scheme, netloc, path, "", ""))
    return ""


def git_remote_commits_url(root: str | Path, remote: str = "origin", name: str = "main") -> str:
    """Return ``<repo-web-url>/commits/<branch>/`` for the configured git remote."""
    root = Path(root)
    if not _is_git_clone(root):
        return ""
    try:
        res = _git(root, "remote", "get-url", str(remote), timeout=5.0)
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode != 0:
        return ""
    base = _remote_web_url(res.stdout.decode("utf-8", "replace").strip())
    if not base:
        return ""
    branch = quote(str(name or "main").strip() or "main", safe="/")
    return f"{base}/commits/{branch}/"


def git_branch_capability(root: str | Path) -> dict:
    """Cheap check used by satellites to advertise git-update support."""
    root = Path(root)
    if not _is_git_clone(root):
        return {"available": False, "reason": "not_git"}
    try:
        result = _git(root, "rev-parse", "--verify", "--quiet", "HEAD", timeout=10.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "reason": f"git_error: {exc}"}
    if result.returncode != 0:
        return {"available": False, "reason": "no_commits"}
    return {
        "available": True,
        "reason": "",
        "local_sha": result.stdout.decode("utf-8", "replace").strip(),
    }


def git_branch_status(root: str | Path, remote: str = "origin", name: str = "main") -> dict:
    """Compare the local checkout with ``remote/name`` without modifying it."""
    root = Path(root)
    info: dict = {
        "available": False,
        "reason": "",
        "remote": str(remote),
        "name": str(name),
        "local_sha": "",
        "remote_sha": "",
        "behind": 0,
        "ahead": 0,
        "dirty": False,
        "latest_subject": "",
        "latest_time": "",
        "commits_url": git_remote_commits_url(root, remote=remote, name=name),
    }
    if not _is_git_clone(root):
        info["reason"] = "not_git"
        return info
    try:
        fetch = _git(root, "fetch", "--quiet", str(remote), str(name), timeout=60.0)
    except (OSError, subprocess.SubprocessError) as exc:
        info["reason"] = f"fetch_failed: {exc}"
        return info
    if fetch.returncode != 0:
        message = fetch.stderr.decode("utf-8", "replace")[:200]
        info["reason"] = f"fetch_failed: {message}"
        return info
    tracking = f"{remote}/{name}"
    try:
        local = _git(root, "rev-parse", "HEAD", timeout=10.0)
        remote_head = _git(root, "rev-parse", "--verify", "--quiet", tracking, timeout=10.0)
    except (OSError, subprocess.SubprocessError) as exc:
        info["reason"] = f"git_error: {exc}"
        return info
    if local.returncode != 0:
        info["reason"] = "no_local_commit"
        return info
    if remote_head.returncode != 0:
        info["reason"] = "remote_branch_missing"
        return info
    info["local_sha"] = local.stdout.decode("utf-8", "replace").strip()
    info["remote_sha"] = remote_head.stdout.decode("utf-8", "replace").strip()
    counts = _git(
        root,
        "rev-list",
        "--left-right",
        "--count",
        f"HEAD...{tracking}",
        timeout=15.0,
    )
    if counts.returncode == 0:
        left, _, right = counts.stdout.decode("utf-8", "replace").partition("\t")
        try:
            info["ahead"] = int(left.strip())
            info["behind"] = int(right.strip())
        except ValueError:
            pass
    # Only tracked modifications/staged changes block updates; untracked files
    # (e.g. local notes) are ignored unless git merge itself detects a conflict.
    status = _git(root, "status", "--porcelain", "--untracked-files=no", timeout=15.0)
    info["dirty"] = bool(status.returncode == 0 and status.stdout.strip())
    log = _git(
        root,
        "log",
        "-1",
        "--format=%h%x09%ci%x09%s",
        tracking,
        timeout=10.0,
    )
    if log.returncode == 0:
        parts = log.stdout.decode("utf-8", "replace").rstrip("\n").split("\t", 2)
        if len(parts) == 3:
            info["latest_subject"] = parts[2]
            info["latest_time"] = parts[1]
            info["latest_sha"] = parts[0]
    info["available"] = True
    return info


def git_branch_sync(
    root: str | Path,
    remote: str = "origin",
    name: str = "main",
    expected_sha: str = "",
) -> dict:
    """Fast-forward the working tree to ``remote/name``.

    Requires clean tracked files and no local unpushed commits; anything else
    raises :class:`UpdateError` without touching the checkout.
    """
    root = Path(root)
    info = git_branch_status(root, remote=remote, name=name)
    if not info["available"]:
        reason = info["reason"]
        if reason == "not_git":
            raise UpdateError("当前目录不是 git 仓库，不支持在线更新（发布包安装请手动替换代码）")
        raise UpdateError(f"分支更新不可用：{reason}")
    if info["dirty"]:
        raise UpdateError("工作区有未提交改动，不执行更新")
    if info["ahead"] > 0:
        raise UpdateError(
            f"本地有 {info['ahead']} 个未推送提交，无法直接快进；请先处理本地提交"
        )
    if info["behind"] == 0:
        return {"updated": False, "old_sha": info["local_sha"], "new_sha": info["local_sha"]}
    if expected_sha and expected_sha != info["remote_sha"]:
        raise UpdateError("远端分支已变化，请重新检查更新")
    old_sha = info["local_sha"]
    merge = _git(root, "merge", "--ff-only", f"{remote}/{name}", timeout=120.0)
    if merge.returncode != 0:
        message = merge.stderr.decode("utf-8", "replace")[:300]
        raise UpdateError(f"git merge --ff-only 失败: {message}")
    new_sha = _git(root, "rev-parse", "HEAD", timeout=10.0)
    return {
        "updated": True,
        "old_sha": old_sha,
        "new_sha": new_sha.stdout.decode("utf-8", "replace").strip(),
    }


# ---------------------------------------------------------------------------
# Code bundle packaging, archive inspection, apply and rollback
# ---------------------------------------------------------------------------


def sha256_file(path: str | Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _parse_version_from_init(text: str) -> str:
    match = _VERSION_ASSIGN_RE.search(text or "")
    return match.group(1).strip() if match else ""


def _read_root_version(root: Path) -> str:
    init_file = root / "dagrunner" / "__init__.py"
    if init_file.is_file():
        try:
            parsed = _parse_version_from_init(init_file.read_text(encoding="utf-8", errors="replace"))
            if parsed:
                return parsed
        except OSError:
            pass
    return __version__


def _is_ignored_rel(rel_posix: str) -> bool:
    parts = [p for p in rel_posix.split("/") if p]
    for part in parts:
        if part in _IGNORED_NAMES:
            return True
    if parts and parts[-1].endswith(_IGNORED_SUFFIXES):
        return True
    return False


def _is_managed_rel(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` belongs to MANAGED_FILES or MANAGED_DIRS."""
    if not rel_posix or _is_ignored_rel(rel_posix):
        return False
    if rel_posix in MANAGED_FILES:
        return True
    for d in MANAGED_DIRS:
        if rel_posix.startswith(f"{d}/"):
            return True
    return False


def iter_managed_files(root: str | Path) -> list[tuple[Path, str]]:
    """Return ``(abs_path, posix_rel_path)`` for all allowlisted code files in ``root``."""
    root = Path(root).resolve()
    items: list[tuple[Path, str]] = []
    seen: set[str] = set()

    for rel in MANAGED_FILES:
        candidate = root / Path(rel)
        if candidate.is_file() and rel not in seen:
            seen.add(rel)
            items.append((candidate, rel))

    for d in MANAGED_DIRS:
        base = root / Path(d)
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                name for name in dirnames if name not in _IGNORED_NAMES
            )
            for filename in sorted(filenames):
                if filename in _IGNORED_NAMES or filename.endswith(_IGNORED_SUFFIXES):
                    continue
                full = Path(dirpath) / filename
                rel = full.relative_to(root).as_posix()
                if rel not in seen:
                    seen.add(rel)
                    items.append((full, rel))
    return items


def compute_code_hash(root: str | Path) -> str:
    """Compute a deterministic SHA-256 hash over all allowlisted code files in ``root``.

    Normalizes CRLF to LF for non-binary files so Windows and Linux checkouts
    with identical source code produce the exact same digest.
    """
    files = sorted(iter_managed_files(root), key=lambda item: item[1])
    if not files:
        return ""
    hasher = hashlib.sha256()
    for full, rel in files:
        try:
            data = full.read_bytes()
        except OSError:
            continue
        if b"\x00" not in data:
            data = data.replace(b"\r\n", b"\n")
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(hashlib.sha256(data).digest())
        hasher.update(b"\n")
    return hasher.hexdigest()


def build_code_bundle(
    root: str | Path,
    output_path: str | Path | None = None,
    *,
    extra_files: dict[str, bytes] | None = None,
) -> dict:
    """Package allowlisted code files from ``root`` into a zip archive."""
    root = Path(root).resolve()
    dest = Path(output_path).resolve() if output_path else (root / "var" / "updates" / "bundle.zip")
    dest.parent.mkdir(parents=True, exist_ok=True)

    files = iter_managed_files(root)
    if not any(rel == "dagrunner/__init__.py" for _, rel in files):
        raise UpdateError(f"无法打包代码：在 {root} 中未找到 dagrunner/__init__.py")

    version = _read_root_version(root)
    cap = git_branch_capability(root)
    git_sha = str(cap.get("local_sha") or "") if cap.get("available") else ""

    manifest = {
        "version": version,
        "git_sha": git_sha,
        "managed_dirs": [d for d in MANAGED_DIRS if (root / Path(d)).is_dir()],
        "managed_files": [f for f in MANAGED_FILES if (root / Path(f)).is_file()],
        "files": [rel for _, rel in files],
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }

    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for full, rel in files:
                zf.write(full, arcname=rel)
            zf.writestr(
                BUNDLE_MANIFEST,
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
            for extra_rel, content in (extra_files or {}).items():
                clean_rel = _sanitize_archive_member(extra_rel)
                zf.writestr(clean_rel, content)
        os.replace(tmp_name, dest)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    digest = sha256_file(dest)
    size = dest.stat().st_size
    return {
        "path": str(dest),
        "version": version,
        "git_sha": git_sha,
        "sha256": digest,
        "size": size,
        "file_count": len(files),
    }


def _sanitize_archive_member(raw_name: str) -> str:
    """Validate an archive member name against path traversal and return posix relative path."""
    name = str(raw_name or "").replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise UpdateError(f"更新包包含非法绝对路径: {raw_name!r}")
    norm = posixpath.normpath(name)
    if norm in (".", "..") or norm.startswith("../") or "/../" in f"/{norm}/":
        raise UpdateError(f"更新包包含非法穿越路径: {raw_name!r}")
    return norm


def _detect_strip_prefix(names: list[str]) -> str:
    """Detect a single wrapper directory (e.g. ``DAG-Runner-1.2.0/``) if present."""
    if "dagrunner/__init__.py" in names:
        return ""
    for name in names:
        if name.endswith("/dagrunner/__init__.py"):
            prefix = name[: -len("dagrunner/__init__.py")]
            # Only strip a single top-level directory prefix.
            if prefix.count("/") == 1:
                return prefix
    return ""


def _parse_requirements(text: str) -> dict[str, str]:
    """Parse non-empty, non-comment requirement lines keyed by normalized package name."""
    reqs: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        pkg = re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0].strip().lower()
        if pkg:
            reqs[pkg] = line
    return reqs


def _diff_requirements(old_text: str, new_text: str) -> list[str]:
    old_map = _parse_requirements(old_text)
    new_map = _parse_requirements(new_text)
    changes: list[str] = []
    for pkg in sorted(set(old_map) | set(new_map)):
        if pkg not in old_map:
            changes.append(f"+ {new_map[pkg]}")
        elif pkg not in new_map:
            changes.append(f"- {old_map[pkg]}")
        elif old_map[pkg] != new_map[pkg]:
            changes.append(f"~ {old_map[pkg]} -> {new_map[pkg]}")
    return changes


def _read_archive_entries(archive_path: Path) -> tuple[str, list[tuple[str, bytes | None]]]:
    """Read and validate all regular file entries from a .zip or .tar(.gz/.tgz) archive.

    Returns ``(archive_kind, [(normalized_rel_path, content_bytes), ...])``
    after stripping any single top-level wrapper folder.
    """
    path = Path(archive_path)
    if not path.is_file():
        raise UpdateError(f"更新包不存在: {path}")

    raw_entries: list[tuple[str, bytes]] = []
    kind = ""
    if zipfile.is_zipfile(path):
        kind = "zip"
        try:
            with zipfile.ZipFile(path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    # Reject symlinks in zip (Unix mode 0o120000).
                    unix_mode = (info.external_attr >> 16) & 0o170000
                    if unix_mode == 0o120000:
                        raise UpdateError(f"更新包不允许包含符号链接: {info.filename}")
                    clean = _sanitize_archive_member(info.filename)
                    raw_entries.append((clean, zf.read(info.filename)))
        except zipfile.BadZipFile as exc:
            raise UpdateError(f"更新包不是有效的 zip 文件: {exc}") from exc
    elif tarfile.is_tarfile(path):
        kind = "tar"
        try:
            with tarfile.open(path, "r:*") as tf:
                for member in tf.getmembers():
                    if member.isdir():
                        continue
                    if member.issym() or member.islnk() or not member.isfile():
                        raise UpdateError(f"更新包不允许包含链接或特殊文件: {member.name}")
                    clean = _sanitize_archive_member(member.name)
                    extracted = tf.extractfile(member)
                    data = extracted.read() if extracted is not None else b""
                    raw_entries.append((clean, data))
        except tarfile.TarError as exc:
            raise UpdateError(f"更新包不是有效的 tar 压缩包: {exc}") from exc
    else:
        raise UpdateError("不支持的更新包格式（仅支持 .zip / .tar.gz / .tgz）")

    names = [name for name, _ in raw_entries]
    prefix = _detect_strip_prefix(names)
    entries: list[tuple[str, bytes]] = []
    for name, data in raw_entries:
        if prefix:
            if not name.startswith(prefix):
                continue
            name = name[len(prefix) :]
        if not name:
            continue
        entries.append((name, data))
    return kind, entries


def inspect_update_archive(
    archive_path: str | Path,
    *,
    current_root: str | Path | None = None,
) -> dict:
    """Validate an uploaded or downloaded update archive and return metadata."""
    path = Path(archive_path).resolve()
    kind, entries = _read_archive_entries(path)
    entry_map = {name: data for name, data in entries}

    init_bytes = entry_map.get("dagrunner/__init__.py")
    if init_bytes is None:
        raise UpdateError("更新包结构无效：未找到 dagrunner/__init__.py")

    version = _parse_version_from_init(init_bytes.decode("utf-8", "replace"))
    if not version:
        raise UpdateError("更新包结构无效：无法解析 dagrunner/__init__.py 中的 __version__")

    git_sha = ""
    manifest_bytes = entry_map.get(BUNDLE_MANIFEST)
    if manifest_bytes:
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8", "replace"))
            if isinstance(manifest, dict):
                git_sha = str(manifest.get("git_sha") or "").strip()
        except ValueError:
            pass

    current_version = _read_root_version(Path(current_root).resolve()) if current_root else __version__
    try:
        cmp = compare_versions(version, current_version)
    except ValueError:
        cmp = 0

    req_diff: list[str] = []
    if "requirements.txt" in entry_map:
        new_req = entry_map["requirements.txt"].decode("utf-8", "replace")
        old_req = ""
        if current_root:
            old_req_path = Path(current_root).resolve() / "requirements.txt"
            if old_req_path.is_file():
                old_req = old_req_path.read_text(encoding="utf-8", errors="replace")
        req_diff = _diff_requirements(old_req, new_req)

    managed_count = sum(1 for name in entry_map if _is_managed_rel(name))
    return {
        "valid": True,
        "kind": kind,
        "version": version,
        "current_version": current_version,
        "is_newer": cmp > 0,
        "is_same": cmp == 0,
        "is_older": cmp < 0,
        "git_sha": git_sha,
        "requirements_changed": bool(req_diff),
        "requirements_diff": req_diff,
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
        "file_count": managed_count,
    }


def _rmtree_retry(target: Path, attempts: int = 5) -> None:
    """Remove a directory tree with short retries for transient Windows locks."""
    for idx in range(attempts):
        if not target.exists():
            return
        try:
            shutil.rmtree(target)
            return
        except OSError:
            if idx == attempts - 1:
                raise
            time.sleep(0.2 * (idx + 1))


def _copy_managed_to_backup(root: Path, backup_dir: Path) -> dict:
    if backup_dir.exists():
        _rmtree_retry(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    backed_dirs: list[str] = []
    backed_files: list[str] = []
    for d in MANAGED_DIRS:
        src = root / Path(d)
        if src.is_dir():
            dst = backup_dir / Path(d)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                src,
                dst,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
            )
            backed_dirs.append(d)
    for f in MANAGED_FILES:
        src = root / Path(f)
        if src.is_file():
            dst = backup_dir / Path(f)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            backed_files.append(f)
    meta = {"dirs": backed_dirs, "files": backed_files}
    (backup_dir / "backup-manifest.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return meta


def apply_code_archive(
    archive_path: str | Path,
    root: str | Path,
    *,
    backup_dir: str | Path | None = None,
    expected_sha256: str = "",
) -> dict:
    """Extract allowlisted code from ``archive_path`` and replace managed paths in ``root``."""
    archive = Path(archive_path).resolve()
    root = Path(root).resolve()

    if expected_sha256:
        actual = sha256_file(archive)
        if actual.lower() != expected_sha256.strip().lower():
            raise UpdateError(
                f"更新包校验失败：期望 {expected_sha256[:12]}，实际 {actual[:12]}"
            )

    info = inspect_update_archive(archive, current_root=root)
    _, entries = _read_archive_entries(archive)

    staging = root / "var" / "updates" / f".staging_{os.getpid()}_{int(time.time() * 1000)}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        present_dirs: set[str] = set()
        present_files: set[str] = set()
        for rel, data in entries:
            if not _is_managed_rel(rel):
                continue
            target = staging / Path(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if rel in MANAGED_FILES:
                present_files.add(rel)
            else:
                for d in MANAGED_DIRS:
                    if rel.startswith(f"{d}/"):
                        present_dirs.add(d)
                        break

        if "dagrunner" not in present_dirs:
            raise UpdateError("更新包缺少 dagrunner 目录")

        resolved_backup: Path | None = None
        if backup_dir is not None:
            resolved_backup = Path(backup_dir).resolve()
            _copy_managed_to_backup(root, resolved_backup)

        replaced_dirs: list[str] = []
        replaced_files: list[str] = []

        for d in MANAGED_DIRS:
            if d not in present_dirs:
                continue
            staged_dir = staging / Path(d)
            dest_dir = root / Path(d)
            if dest_dir.exists():
                _rmtree_retry(dest_dir)
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staged_dir), str(dest_dir))
            replaced_dirs.append(d)

        for f in MANAGED_FILES:
            if f not in present_files:
                continue
            staged_file = staging / Path(f)
            dest_file = root / Path(f)
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_file, dest_file)
            replaced_files.append(f)

        return {
            "version": info["version"],
            "git_sha": info["git_sha"],
            "sha256": info["sha256"],
            "replaced_dirs": replaced_dirs,
            "replaced_files": replaced_files,
            "backup_dir": str(resolved_backup) if resolved_backup else "",
        }
    finally:
        if staging.exists():
            try:
                _rmtree_retry(staging)
            except OSError:
                pass


def rollback_code_backup(backup_dir: str | Path, root: str | Path) -> bool:
    """Restore managed directories and files from ``backup_dir`` into ``root``."""
    backup = Path(backup_dir).resolve()
    root = Path(root).resolve()
    manifest_path = backup / "backup-manifest.json"
    if not backup.is_dir() or not manifest_path.is_file():
        return False
    try:
        meta = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    backed_dirs = set(meta.get("dirs") or [])
    backed_files = set(meta.get("files") or [])

    for d in MANAGED_DIRS:
        dest = root / Path(d)
        src = backup / Path(d)
        if d in backed_dirs and src.is_dir():
            if dest.exists():
                _rmtree_retry(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest)
        elif d not in backed_dirs and dest.exists():
            _rmtree_retry(dest)

    for f in MANAGED_FILES:
        dest = root / Path(f)
        src = backup / Path(f)
        if f in backed_files and src.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        elif f not in backed_files and dest.exists():
            try:
                dest.unlink()
            except OSError:
                pass
    return True
