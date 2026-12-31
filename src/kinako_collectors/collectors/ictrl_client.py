"""iCTRL client protocol, subprocess RPC adapter, and blocked-response guards."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore[misc, assignment]

from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError

BLOCKED_REASONS = ("captcha", "rate_limit")
TRUSTED_RPC_BLOCKED_REASONS = frozenset({
    "captcha",
    "rate_limit",
    "security_challenge",
    "system_alert",
    "device_locked",
    "login_required",
    "account_locked",
})


class ICtrlTransportError(RuntimeError):
    """Error raised when the local iCTRL CLI / RPC call fails."""


class DeviceLockedError(RuntimeError):
    """Error raised when preflight device_info does not explicitly report screen_locked=false."""


def check_blocked(state: Any) -> None:
    if not isinstance(state, dict):
        return
    blocked = state.get("blocked_by")
    if isinstance(blocked, str) and blocked.strip():
        raw_reason = blocked.strip()
        normalized = raw_reason.lower()
        if normalized in BLOCKED_REASONS:
            raise CollectorBlockedError(
                normalized,
                f"Hard stop on {normalized}; never attempt anti-bot or CAPTCHA bypass.",
            )
        if normalized in TRUSTED_RPC_BLOCKED_REASONS:
            raise CollectorBlockedError(normalized, f"Collection blocked by {normalized}.")
        raise CollectorBlockedError(
            "blocked_by_remote",
            f"Collection blocked by remote helper: {raw_reason}",
        )


class ICtrlClient(Protocol):
    """Transport interface wrapping a user-installed local iCTRL CLI or RPC helper."""

    def device_info(self) -> Dict[str, Any]:
        ...

    def launch_app(self, bundle_id: str) -> Dict[str, Any]:
        ...

    def find_element(
        self,
        *,
        element_id: str,
        bundle_id: Optional[str] = None,
        match: Optional[str] = None,
    ) -> Dict[str, Any]:
        ...

    def tap(
        self,
        *,
        ref: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> Dict[str, Any]:
        ...

    def page_source(
        self,
        *,
        visible_only: bool = True,
        max_children: int = 50,
    ) -> Dict[str, Any]:
        ...

    def collect(self, *, pages: int = 3, source: Optional[str] = None) -> Dict[str, Any]:
        ...

    def screenshot(self) -> Optional[bytes]:
        ...


_SCAN_LINE_RE = re.compile(
    r"^(?P<name>.+?)\s+id=(?P<id>[0-9a-fA-F]+)\s+(?P<reach>.+?)\s*$"
)
_SCAN_LAN_HOST_RE = re.compile(
    r"\bLAN\s+([0-9]+(?:\.[0-9]+){3}:[0-9]+|\[[^\]]+\]:[0-9]+)"
)
_SCAN_PAIRED_SUFFIX_RE = re.compile(r"(?:^|\s)paired$")


def _no_proxy_env() -> Dict[str, str]:
    env = dict(os.environ)
    # Bypass local HTTP/SOCKS proxies (e.g. Surge) for local LAN/AWDL iCTRL calls.
    env["no_proxy"] = "*"
    env["NO_PROXY"] = "*"
    return env


def extract_command_transport(
    command: Sequence[str],
) -> Tuple[List[str], Optional[str], Optional[str]]:
    """Splits explicit `--host` / `--nearby` transport flags from a base iCTRL command."""
    base: List[str] = []
    explicit_host: Optional[str] = None
    explicit_nearby: Optional[str] = None
    idx = 0
    tokens = list(command)
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--host" and idx + 1 < len(tokens):
            explicit_host = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--host="):
            explicit_host = tok[len("--host=") :]
            idx += 1
            continue
        if tok == "--nearby" and idx + 1 < len(tokens):
            explicit_nearby = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--nearby="):
            explicit_nearby = tok[len("--nearby=") :]
            idx += 1
            continue
        base.append(tok)
        idx += 1
    return base, explicit_host, explicit_nearby


def parse_scan_output(stdout: str) -> List[Dict[str, Any]]:
    """Parses `ictrl_rpc.py scan` output lines into structured discovery records."""
    devices: List[Dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or "id=" not in line:
            continue
        paired = bool(_SCAN_PAIRED_SUFFIX_RE.search(line))
        if paired:
            line = _SCAN_PAIRED_SUFFIX_RE.sub("", line).strip()
        match = _SCAN_LINE_RE.match(line)
        if not match:
            continue
        reach = match.group("reach").strip()
        lan_match = _SCAN_LAN_HOST_RE.search(reach)
        devices.append({
            "name": match.group("name").strip(),
            "id": match.group("id").strip(),
            "lan_host": lan_match.group(1) if lan_match else None,
            "has_awdl": "awdl" in reach.lower(),
            "paired": paired,
        })
    return devices


def select_scan_endpoints(
    devices: Sequence[Dict[str, Any]],
    nearby_id: Optional[str],
) -> List[List[str]]:
    """Returns ordered transport flag lists (LAN `--host` first, AWDL `--nearby` fallback)."""
    query = (nearby_id or "").strip()
    if not query or query.lower() == "auto":
        paired = [d for d in devices if d.get("paired")]
        if len(paired) == 1:
            matched = paired[0]
        elif len(paired) > 1:
            raise ICtrlTransportError(
                "Multiple paired iCTRL devices discovered; set nearby_id to choose one."
            )
        elif len(devices) == 1:
            matched = devices[0]
        else:
            return []
    else:
        q = query.lower()
        hits = [
            d
            for d in devices
            if str(d.get("name") or "").lower() == q
            or (len(q) >= 4 and str(d.get("id") or "").lower().startswith(q))
        ]
        distinct_ids = {str(d.get("id") or "").lower() for d in hits}
        if len(distinct_ids) > 1:
            raise ICtrlTransportError(f"nearby_id {query!r} matched multiple iCTRL devices.")
        if not hits:
            return []
        matched = hits[0]

    candidates: List[List[str]] = []
    lan_host = matched.get("lan_host")
    if isinstance(lan_host, str) and lan_host.strip():
        candidates.append(["--host", lan_host.strip()])
    if matched.get("has_awdl"):
        target = str(matched.get("id") or matched.get("name") or query).strip()
        if target:
            candidates.append(["--nearby", target])
    return candidates


class SubprocessICtrlClient:
    """Invokes a local `ictrl` CLI or `ictrl_rpc.py` subprocess (`<cmd> call <method> <json>`)."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
        nearby_id: Optional[str] = None,
        scan_wait_seconds: float = 3.0,
    ) -> None:
        if not command:
            raise ValueError("iCTRL command must not be empty")
        base_cmd, explicit_host, explicit_nearby = extract_command_transport(command)
        self._base_command = base_cmd or list(command)
        self.timeout_seconds = timeout_seconds
        self.scan_wait_seconds = max(0.5, float(scan_wait_seconds))
        requested_nearby = (nearby_id or "").strip() or None
        resolved_nearby = requested_nearby or (explicit_nearby or "").strip() or None

        if explicit_host and not requested_nearby:
            self.nearby_id: Optional[str] = None
            self.uses_discovery = False
            self.command = list(command)
        elif resolved_nearby is not None:
            self.nearby_id = resolved_nearby
            self.uses_discovery = True
            self.command = (
                [*self._base_command, "--nearby", resolved_nearby]
                if resolved_nearby.lower() != "auto"
                else list(self._base_command)
            )
        else:
            self.nearby_id = None
            self.uses_discovery = False
            self.command = list(command)

    def scan_devices(self, *, wait_seconds: Optional[float] = None) -> List[Dict[str, Any]]:
        wait = self.scan_wait_seconds if wait_seconds is None else max(0.5, float(wait_seconds))
        args = [*self._base_command, "scan", "--wait", f"{wait:.1f}"]
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            env=_no_proxy_env(),
            timeout=max(self.timeout_seconds, wait + 10.0),
            check=False,
        )
        if proc.returncode != 0:
            raise ICtrlTransportError(f"iCTRL scan failed (exit {proc.returncode})")
        return parse_scan_output(proc.stdout)

    def probe_and_select_endpoint(
        self,
        *,
        wait_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Discovers iCTRL endpoints via `scan`, preferring LAN `--host` and falling back to AWDL."""
        devices = self.scan_devices(wait_seconds=wait_seconds)
        candidates = select_scan_endpoints(devices, self.nearby_id)
        if not candidates:
            raise ICtrlTransportError("No matching iCTRL device found during discovery scan")
        last_exc: Optional[Exception] = None
        for flags in candidates:
            self.command = [*self._base_command, *flags]
            try:
                return self.device_info()
            except (ICtrlTransportError, subprocess.TimeoutExpired) as exc:
                last_exc = exc
        raise ICtrlTransportError("Discovered iCTRL endpoints did not answer device_info") from last_exc

    def _call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = [*self.command, "call", method]
        if params:
            args.append(json.dumps(params, ensure_ascii=False, sort_keys=True))
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            env=_no_proxy_env(),
            timeout=self.timeout_seconds,
            check=False,
        )
        if proc.returncode != 0:
            raise ICtrlTransportError(f"iCTRL {method} failed (exit {proc.returncode})")
        raw_out = proc.stdout.strip()
        if not raw_out:
            return {}
        try:
            parsed = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            raise ICtrlTransportError(f"iCTRL {method} returned invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ICtrlTransportError(f"iCTRL {method} returned non-object JSON")
        if "error" in parsed and parsed["error"] is not None:
            err = parsed["error"]
            err_code = err.get("code") if isinstance(err, dict) else None
            suffix = f" (code {err_code})" if isinstance(err_code, int) else ""
            raise ICtrlTransportError(f"iCTRL {method} RPC error{suffix}")
        if "result" in parsed:
            result = parsed["result"]
            if isinstance(result, dict):
                return result
            if result is None:
                return {}
            return {"value": result}
        return parsed

    def device_info(self) -> Dict[str, Any]:
        return self._call("device_info")

    def launch_app(self, bundle_id: str) -> Dict[str, Any]:
        return self._call("launch_app", {"bundle_id": bundle_id})

    def find_element(
        self,
        *,
        element_id: str,
        bundle_id: Optional[str] = None,
        match: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"element_id": element_id}
        if bundle_id is not None:
            params["bundle_id"] = bundle_id
        if match is not None:
            params["match"] = match
        return self._call("find_element", params)

    def tap(
        self,
        *,
        ref: Optional[str] = None,
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> Dict[str, Any]:
        if ref:
            return self._call("tap", {"ref": ref})
        if x is not None and y is not None:
            return self._call("tap", {"x": float(x), "y": float(y)})
        raise ValueError("tap requires either ref or (x, y)")

    def page_source(
        self,
        *,
        visible_only: bool = True,
        max_children: int = 50,
        bundle_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "visible_only": bool(visible_only),
            "max_children": int(max_children),
        }
        if bundle_id:
            params["bundle_id"] = str(bundle_id)
        return self._call("page_source", params)

    def swipe(
        self,
        *,
        direction: str,
        distance: int,
        x: float,
        y: float,
        velocity: str = "precise",
    ) -> Dict[str, Any]:
        return self._call(
            "swipe",
            {
                "direction": str(direction),
                "distance": int(distance),
                "x": float(x),
                "y": float(y),
                "velocity": str(velocity),
            },
        )

    def home(self) -> Dict[str, Any]:
        return self._call("home", {})

    def collect(self, *, pages: int = 3, source: Optional[str] = None) -> Dict[str, Any]:
        params: Dict[str, Any] = {"pages": int(pages)}
        if source:
            params["source"] = str(source)
        return self._call("collect", params)

    def screenshot(self) -> Optional[bytes]:
        payload = self._call("screenshot", {"format": "png", "scale": 2.0})
        check_blocked(payload)
        b64 = payload.get("png_base64") or payload.get("data")
        if isinstance(b64, str) and b64:
            return base64.b64decode(b64)
        return None

    def screen_text(self) -> Dict[str, Any]:
        return self._call("screen_text", {})

    def page(self, *, direction: str = "down") -> Dict[str, Any]:
        return self._call("page", {"direction": direction})

    def stop_server(self) -> None:
        try:
            self._call("config", {"stop_server": True})
        except (ICtrlTransportError, subprocess.TimeoutExpired, OSError):
            pass


def launch_devicectl_runner(
    device_udid: str,
    bundle_id: str,
    *,
    timeout_seconds: float = 20.0,
) -> None:
    """Launches an already-installed iCTRL runner on a paired iOS device via macOS `devicectl`."""
    proc = subprocess.run(
        [
            "xcrun",
            "devicectl",
            "device",
            "process",
            "launch",
            "--device",
            device_udid,
            bundle_id,
        ],
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if proc.returncode == 0:
        return
    combined = f"{proc.stderr or ''} {proc.stdout or ''}".lower()
    if any(tok in combined for tok in ("locked", "passcode", "unlock")):
        raise DeviceLockedError("Device is locked; unlock the phone so devicectl can start iCTRL.")
    raise ICtrlTransportError(f"devicectl launch failed (exit {proc.returncode})")


def ensure_runner_ready(
    client: ICtrlClient,
    *,
    runner_device_udid: Optional[str] = None,
    runner_bundle_id: Optional[str] = None,
    poll_attempts: int = 8,
    poll_interval_seconds: float = 1.5,
) -> Dict[str, Any]:
    """Queries `device_info()` (with LAN-first discovery if enabled), optionally auto-launching via `devicectl`."""

    def _probe(scan_wait: Optional[float] = None) -> Dict[str, Any]:
        if getattr(client, "uses_discovery", False) and hasattr(client, "probe_and_select_endpoint"):
            return client.probe_and_select_endpoint(wait_seconds=scan_wait)  # type: ignore[attr-defined]
        return client.device_info()

    try:
        return _probe()
    except (ICtrlTransportError, subprocess.TimeoutExpired):
        if not runner_device_udid or not runner_bundle_id:
            raise

    launch_devicectl_runner(runner_device_udid, runner_bundle_id)
    last_exc: Optional[Exception] = None
    for _ in range(max(1, poll_attempts)):
        time.sleep(poll_interval_seconds)
        try:
            return _probe(scan_wait=2.5)
        except (ICtrlTransportError, subprocess.TimeoutExpired) as exc:
            last_exc = exc
    raise ICtrlTransportError("iCTRL runner launched via devicectl but did not answer device_info") from last_exc


def wait_for_unlocked_device(
    client: ICtrlClient,
    *,
    runner_device_udid: Optional[str] = None,
    runner_bundle_id: Optional[str] = None,
    unlock_wait_seconds: float = 0.0,
    poll_interval_seconds: float = 3.0,
    sleep_fn: Any = time.sleep,
    monotonic_fn: Any = time.monotonic,
) -> Dict[str, Any]:
    """Ensures iCTRL is reachable and unlocked, optionally waiting up to `unlock_wait_seconds` for unlock."""
    deadline = monotonic_fn() + max(0.0, float(unlock_wait_seconds))
    while True:
        try:
            info = ensure_runner_ready(
                client,
                runner_device_udid=runner_device_udid,
                runner_bundle_id=runner_bundle_id,
            )
            check_blocked(info)
            system = info.get("system")
            if isinstance(system, dict) and system.get("screen_locked") is False:
                return info
            pending_exc: Exception = DeviceLockedError(
                "Phone screen lock state is locked or unknown; unlock the device before collecting."
            )
        except (DeviceLockedError, ICtrlTransportError) as exc:
            pending_exc = exc

        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            raise pending_exc
        sleep_fn(min(max(0.1, float(poll_interval_seconds)), remaining))
