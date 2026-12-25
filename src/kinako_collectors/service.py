"""macOS launchd background service management (`kinako-collect service`)."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from kinako_collectors.config import ConfigError, default_config_path, load_config
from kinako_collectors.delivery.status import read_collector_statuses
from kinako_collectors.protocol import validate_collector_name
from kinako_collectors.templates.presets import render_launchd_plist

DEFAULT_SERVICE_LABEL = "org.zaxh.kinako.collectors"
_SERVICE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BOOTOUT_NOT_LOADED_PHRASES = (
    "no such process",
    "could not find service",
    "could not find specified service",
    "not loaded",
)

SubprocessRunner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def validate_service_label(label: str) -> str:
    """Validates a launchd service label as a single safe filename component."""
    cleaned = (label or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SERVICE_LABEL_RE.match(cleaned)
    ):
        raise ValueError(
            f"Invalid launchd label {label!r}; expected reverse-DNS identifier matching [A-Za-z0-9._-]."
        )
    return cleaned


def default_launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def default_log_paths() -> Tuple[Path, Path]:
    logs = Path.home() / "Library" / "Logs"
    return logs / "kinako-collectors.out.log", logs / "kinako-collectors.err.log"


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=20, check=False)


def _gui_domain(uid: Optional[int] = None) -> str:
    effective_uid = os.getuid() if uid is None else int(uid)
    return f"gui/{effective_uid}"


def _is_bootout_not_loaded(proc: subprocess.CompletedProcess) -> bool:
    if proc.returncode == 0:
        return True
    combined = f"{proc.stderr or ''} {proc.stdout or ''}".lower()
    if any(phrase in combined for phrase in _BOOTOUT_NOT_LOADED_PHRASES):
        return True
    if proc.returncode in (3, 113):
        if not combined.strip():
            return True
        if re.search(rf"\bboot-out failed:\s*{proc.returncode}(?:\b|:)", combined):
            return True
    return False


def _write_plist_safely(plist_path: Path, content: str, *, expected_label: str) -> None:
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        st = os.lstat(plist_path)
        if stat.S_ISLNK(st.st_mode):
            raise RuntimeError(f"Refusing to overwrite symlink plist: {plist_path}")
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"Refusing to overwrite non-regular plist path: {plist_path}")
        # Verify an existing plist belongs to this service label before overwriting.
        existing = plistlib.loads(plist_path.read_bytes())
        if not isinstance(existing, dict) or existing.get("Label") != expected_label:
            raise RuntimeError(
                f"Existing plist at {plist_path} does not match expected label {expected_label!r}."
            )
    except FileNotFoundError:
        pass
    except (plistlib.InvalidFileException, ValueError, OSError) as exc:
        raise RuntimeError(f"Refusing to overwrite unreadable plist at {plist_path}: {exc}") from exc

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=str(plist_path.parent), prefix=f".{plist_path.name}.tmp.")
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(plist_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _verify_plist_ownership_for_delete(plist_path: Path, expected_label: str) -> bool:
    """Returns True if plist exists, is regular, and declares `Label == expected_label`."""
    try:
        st = os.lstat(plist_path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"Refusing to remove symlink plist: {plist_path}")
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"Refusing to remove non-regular plist path: {plist_path}")
    try:
        parsed = plistlib.loads(plist_path.read_bytes())
    except (plistlib.InvalidFileException, ValueError, OSError) as exc:
        raise RuntimeError(f"Refusing to remove unreadable plist at {plist_path}: {exc}") from exc
    if not isinstance(parsed, dict) or parsed.get("Label") != expected_label:
        raise RuntimeError(
            f"Refusing to remove plist at {plist_path}: Label does not match {expected_label!r}."
        )
    return True


def install_service(
    *,
    config_path: Optional[Path] = None,
    label: str = DEFAULT_SERVICE_LABEL,
    interval_seconds: int = 900,
    collector_name: Optional[str] = None,
    executable: Optional[str] = None,
    launch_agents_dir: Optional[Path] = None,
    stdout_path: Optional[Path] = None,
    stderr_path: Optional[Path] = None,
    runner: Optional[SubprocessRunner] = None,
    platform_name: Optional[str] = None,
    uid: Optional[int] = None,
) -> Dict[str, Any]:
    """Writes the LaunchAgent plist and loads it via `launchctl bootstrap`."""
    active_platform = platform_name if platform_name is not None else sys.platform
    if active_platform != "darwin":
        raise RuntimeError("`kinako-collect service install` requires macOS (launchd).")

    safe_label = validate_service_label(label)
    cfg_path = config_path.expanduser() if config_path else default_config_path()
    cfg = load_config(cfg_path)
    selected_collector: Optional[str] = None
    if collector_name is not None and str(collector_name).strip():
        selected_collector = validate_collector_name(str(collector_name))
        known_names = {entry.name for entry in cfg.collectors}
        if selected_collector not in known_names:
            raise ValueError(
                f"Collector {selected_collector!r} not found in config ({sorted(known_names)})."
            )

    exec_path = (executable or "").strip() or shutil.which("kinako-collect")
    if not exec_path:
        raise RuntimeError(
            "`kinako-collect` executable not found on PATH; install with "
            "`uv tool install --editable .` (or `python3 -m pip install -e . --no-build-isolation`) "
            "or pass `--executable <path>`."
        )

    default_out, default_err = default_log_paths()
    out_log = stdout_path.expanduser() if stdout_path else default_out
    err_log = stderr_path.expanduser() if stderr_path else default_err
    out_log.parent.mkdir(parents=True, exist_ok=True)
    err_log.parent.mkdir(parents=True, exist_ok=True)

    plist_xml = render_launchd_plist(
        executable=exec_path,
        config_path=str(cfg_path),
        label=safe_label,
        interval_seconds=interval_seconds,
        collector_name=selected_collector,
        stdout_path=str(out_log),
        stderr_path=str(err_log),
    )

    agents_dir = launch_agents_dir.expanduser() if launch_agents_dir else default_launch_agents_dir()
    plist_path = agents_dir / f"{safe_label}.plist"
    _write_plist_safely(plist_path, plist_xml, expected_label=safe_label)

    exec_fn = runner or _default_runner
    domain = _gui_domain(uid)
    bootout_proc = exec_fn(["launchctl", "bootout", domain, str(plist_path)])
    if not _is_bootout_not_loaded(bootout_proc):
        detail = (bootout_proc.stderr or bootout_proc.stdout or "").strip() or f"exit {bootout_proc.returncode}"
        raise RuntimeError(f"launchctl bootout before reinstall failed: {detail}")

    boot_proc = exec_fn(["launchctl", "bootstrap", domain, str(plist_path)])
    if boot_proc.returncode != 0:
        detail = (boot_proc.stderr or boot_proc.stdout or "").strip() or f"exit {boot_proc.returncode}"
        raise RuntimeError(f"launchctl bootstrap failed: {detail}")

    return {
        "installed": True,
        "label": safe_label,
        "plist_path": str(plist_path),
        "interval_seconds": int(interval_seconds),
        "collector_name": selected_collector,
        "stdout_path": str(out_log),
        "stderr_path": str(err_log),
    }


def uninstall_service(
    *,
    label: str = DEFAULT_SERVICE_LABEL,
    launch_agents_dir: Optional[Path] = None,
    runner: Optional[SubprocessRunner] = None,
    platform_name: Optional[str] = None,
    uid: Optional[int] = None,
) -> Dict[str, Any]:
    """Unloads the LaunchAgent and removes its verified plist file only after clean bootout."""
    active_platform = platform_name if platform_name is not None else sys.platform
    if active_platform != "darwin":
        raise RuntimeError("`kinako-collect service uninstall` requires macOS (launchd).")

    safe_label = validate_service_label(label)
    agents_dir = launch_agents_dir.expanduser() if launch_agents_dir else default_launch_agents_dir()
    plist_path = agents_dir / f"{safe_label}.plist"

    owned_plist = _verify_plist_ownership_for_delete(plist_path, safe_label)

    exec_fn = runner or _default_runner
    domain = _gui_domain(uid)
    bootout_proc = exec_fn(["launchctl", "bootout", domain, str(plist_path)])
    if not _is_bootout_not_loaded(bootout_proc):
        detail = (bootout_proc.stderr or bootout_proc.stdout or "").strip() or f"exit {bootout_proc.returncode}"
        raise RuntimeError(f"launchctl bootout failed (plist preserved): {detail}")

    removed = False
    if owned_plist:
        plist_path.unlink()
        removed = True

    return {
        "uninstalled": True,
        "label": safe_label,
        "plist_path": str(plist_path),
        "removed_plist": removed,
    }


def service_status(
    *,
    config_path: Optional[Path] = None,
    label: str = DEFAULT_SERVICE_LABEL,
    launch_agents_dir: Optional[Path] = None,
    runner: Optional[SubprocessRunner] = None,
    platform_name: Optional[str] = None,
    uid: Optional[int] = None,
) -> Dict[str, Any]:
    """Reports LaunchAgent registration state plus lazy-read collector health statuses."""
    safe_label = validate_service_label(label)
    active_platform = platform_name if platform_name is not None else sys.platform
    agents_dir = launch_agents_dir.expanduser() if launch_agents_dir else default_launch_agents_dir()
    plist_path = agents_dir / f"{safe_label}.plist"
    plist_exists = plist_path.is_file()

    loaded = False
    launchctl_detail = "launchd unavailable on non-macOS platform"
    if active_platform == "darwin":
        exec_fn = runner or _default_runner
        domain = _gui_domain(uid)
        proc = exec_fn(["launchctl", "print", f"{domain}/{safe_label}"])
        loaded = proc.returncode == 0
        launchctl_detail = "loaded" if loaded else ((proc.stderr or proc.stdout or "not loaded").strip())

    cfg_path = config_path.expanduser() if config_path else default_config_path()
    collectors: List[Dict[str, Any]] = []
    config_error: Optional[str] = None
    if cfg_path.is_file():
        try:
            cfg = load_config(cfg_path)
            names = [entry.name for entry in cfg.collectors]
            collectors = read_collector_statuses(cfg.delivery, names)
        except ConfigError as exc:
            config_error = str(exc)

    payload: Dict[str, Any] = {
        "label": safe_label,
        "plist_exists": plist_exists,
        "plist_path": str(plist_path),
        "loaded": loaded,
        "launchd_detail": launchctl_detail,
        "collectors": collectors,
    }
    if config_error:
        payload["config_error"] = config_error
    return payload


def read_service_logs(
    *,
    lines: int = 50,
    stdout_path: Optional[Path] = None,
    stderr_path: Optional[Path] = None,
) -> Dict[str, List[str]]:
    """Reads the last `lines` lines from LaunchAgent stdout and stderr logs."""
    default_out, default_err = default_log_paths()
    out_path = stdout_path.expanduser() if stdout_path else default_out
    err_path = stderr_path.expanduser() if stderr_path else default_err
    cap = max(1, int(lines))

    def tail(path: Path) -> List[str]:
        if not path.is_file():
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
        return text.splitlines()[-cap:]

    return {
        "stdout_path": [str(out_path)],
        "stdout": tail(out_path),
        "stderr_path": [str(err_path)],
        "stderr": tail(err_path),
    }


def format_service_status_text(status_payload: Dict[str, Any]) -> str:
    """Formats `service_status()` output for human terminal reading."""
    lines = [
        f"Service: {status_payload['label']}",
        f"  plist: {'present' if status_payload['plist_exists'] else 'missing'} ({status_payload['plist_path']})",
        f"  launchd: {'loaded' if status_payload['loaded'] else status_payload['launchd_detail']}",
    ]
    if status_payload.get("config_error"):
        lines.append(f"  config_error: {status_payload['config_error']}")
    collectors = status_payload.get("collectors") or []
    if collectors:
        lines.append("Collectors:")
        for item in collectors:
            detail = f"  - {item['collector']}: {item['status']} [{item['scope']}]"
            if item.get("updated_at"):
                detail += f" updated={item['updated_at']}"
            if item.get("last_event_at"):
                detail += f" last_event={item['last_event_at']}"
            if item.get("error_code"):
                detail += f" error={item['error_code']}"
            lines.append(detail)
    return "\n".join(lines)


def format_service_status_json(status_payload: Dict[str, Any]) -> str:
    return json.dumps(status_payload, ensure_ascii=False, sort_keys=True)
