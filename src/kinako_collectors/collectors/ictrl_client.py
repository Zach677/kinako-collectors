"""iCTRL client protocol, subprocess RPC adapter, and blocked-response guards."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from typing import Any, Dict, Optional, Sequence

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


class SubprocessICtrlClient:
    """Invokes a local `ictrl` CLI or `ictrl_rpc.py` subprocess (`<cmd> call <method> <json>`)."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not command:
            raise ValueError("iCTRL command must not be empty")
        self.command = list(command)
        self.timeout_seconds = timeout_seconds

    def _call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = [*self.command, "call", method]
        if params:
            args.append(json.dumps(params, ensure_ascii=False, sort_keys=True))
        env = dict(os.environ)
        # Bypass local HTTP/SOCKS proxies (e.g. Surge) for local LAN/AWDL iCTRL calls.
        env["no_proxy"] = "*"
        env["NO_PROXY"] = "*"
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            env=env,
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
    ) -> Dict[str, Any]:
        return self._call(
            "page_source",
            {"visible_only": bool(visible_only), "max_children": int(max_children)},
        )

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
    """Queries `device_info()`, optionally auto-launching the iCTRL runner via `devicectl` if unreachable."""
    try:
        return client.device_info()
    except (ICtrlTransportError, subprocess.TimeoutExpired):
        if not runner_device_udid or not runner_bundle_id:
            raise

    launch_devicectl_runner(runner_device_udid, runner_bundle_id)
    last_exc: Optional[Exception] = None
    for _ in range(max(1, poll_attempts)):
        time.sleep(poll_interval_seconds)
        try:
            return client.device_info()
        except (ICtrlTransportError, subprocess.TimeoutExpired) as exc:
            last_exc = exc
    raise ICtrlTransportError("iCTRL runner launched via devicectl but did not answer device_info") from last_exc
