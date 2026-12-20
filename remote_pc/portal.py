from __future__ import annotations

import asyncio
import logging
import os
import secrets
from typing import Any, Callable

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus

log = logging.getLogger("remote_pc.portal")

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"
RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
SC_IFACE = "org.freedesktop.portal.ScreenCast"

BUTTON_CODES = {
    "left": 272,    # BTN_LEFT
    "right": 273,   # BTN_RIGHT
    "middle": 274,  # BTN_MIDDLE
}


class PortalError(RuntimeError):
    pass


class RemoteDesktopPortal:
    def __init__(
        self,
        restore_token: str = "",
        on_restore_token: Callable[[str], None] | None = None,
    ) -> None:
        self._restore_token = restore_token
        self._on_restore_token = on_restore_token
        self._bus: MessageBus | None = None
        self._session_handle: str | None = None
        self._pw_fd: int | None = None
        self.node_id: int | None = None
        self.width: int = 1920
        self.height: int = 1080
        self._lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[tuple[int, dict[str, Any]]]] = {}
        self._handler_installed = False

    @property
    def is_active(self) -> bool:
        return self._session_handle is not None and self._pw_fd is not None and self.node_id is not None

    def _sender_path(self) -> str:
        assert self._bus is not None and self._bus.unique_name
        return self._bus.unique_name[1:].replace(".", "_")

    def _on_message(self, msg: Message) -> bool:
        if msg.message_type != MessageType.SIGNAL:
            return False
        if msg.interface == REQUEST_IFACE and msg.member == "Response":
            fut = self._pending.pop(msg.path or "", None)
            if fut and not fut.done():
                code = int(msg.body[0]) if msg.body else 2
                results = msg.body[1] if len(msg.body) > 1 and isinstance(msg.body[1], dict) else {}
                fut.set_result((code, results))
                return True
        elif msg.interface == SESSION_IFACE and msg.member == "Closed":
            if msg.path and msg.path == self._session_handle:
                log.warning("Portal session %s closed externally", self._session_handle)
                self._clear_state()
                return True
        return False

    def _clear_state(self) -> None:
        self._session_handle = None
        self.node_id = None
        if self._pw_fd is not None:
            try:
                os.close(self._pw_fd)
            except OSError:
                pass
            self._pw_fd = None

    async def _ensure_bus(self) -> MessageBus:
        if self._bus is None or not self._bus.connected:
            self._bus = await MessageBus(negotiate_unix_fd=True).connect()
            self._handler_installed = False
        if not self._handler_installed:
            self._bus.add_message_handler(self._on_message)
            self._handler_installed = True
        return self._bus

    async def _add_match(self, rule: str) -> None:
        bus = await self._ensure_bus()
        reply = await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[rule],
            )
        )
        if reply.message_type == MessageType.ERROR:
            log.warning("AddMatch failed for %s: %s", rule, reply.body)

    async def _remove_match(self, rule: str) -> None:
        if self._bus is None or not self._bus.connected:
            return
        try:
            await self._bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="RemoveMatch",
                    signature="s",
                    body=[rule],
                )
            )
        except Exception:
            pass

    async def _call_request(
        self,
        interface: str,
        member: str,
        signature: str,
        body: list[Any],
        options_index: int,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        bus = await self._ensure_bus()
        token = f"rpc_{secrets.token_hex(8)}"
        req_path = f"/org/freedesktop/portal/desktop/request/{self._sender_path()}/{token}"
        match_rule = f"type='signal',interface='{REQUEST_IFACE}',member='Response',path='{req_path}'"

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
        self._pending[req_path] = fut
        await self._add_match(match_rule)

        opts = dict(body[options_index])
        opts["handle_token"] = Variant("s", token)
        body = list(body)
        body[options_index] = opts

        try:
            reply = await bus.call(
                Message(
                    destination=PORTAL_BUS,
                    path=PORTAL_PATH,
                    interface=interface,
                    member=member,
                    signature=signature,
                    body=body,
                )
            )
            if reply.message_type == MessageType.ERROR:
                raise PortalError(f"{interface}.{member} error: {reply.body}")
            if reply.body and reply.body[0] and reply.body[0] != req_path:
                # Portal returned an unexpected request handle; track it as well.
                alt = str(reply.body[0])
                self._pending.pop(req_path, None)
                self._pending[alt] = fut
                alt_rule = f"type='signal',interface='{REQUEST_IFACE}',member='Response',path='{alt}'"
                await self._add_match(alt_rule)
                try:
                    code, results = await asyncio.wait_for(fut, timeout=timeout)
                finally:
                    await self._remove_match(alt_rule)
            else:
                code, results = await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_path, None)
            await self._remove_match(match_rule)

        if code != 0:
            raise PortalError(f"{interface}.{member} rejected/failed (code={code})")
        return results

    @staticmethod
    def _unwrap(val: Any) -> Any:
        return val.value if isinstance(val, Variant) else val

    async def start(self) -> None:
        async with self._lock:
            if self.is_active:
                return
            await self._start_locked()

    async def _start_locked(self) -> None:
        self._clear_state()
        await self._ensure_bus()
        sess_token = f"rpcs_{secrets.token_hex(8)}"

        # 1. CreateSession
        res = await self._call_request(
            RD_IFACE,
            "CreateSession",
            "a{sv}",
            [{"session_handle_token": Variant("s", sess_token)}],
            options_index=0,
        )
        session_handle = str(self._unwrap(res.get("session_handle", "")))
        if not session_handle:
            raise PortalError("CreateSession returned empty session_handle")
        self._session_handle = session_handle

        await self._add_match(
            f"type='signal',interface='{SESSION_IFACE}',member='Closed',path='{session_handle}'"
        )

        # 2. SelectDevices (persist_mode & restore_token belong here for RemoteDesktop)
        dev_opts: dict[str, Variant] = {
            "types": Variant("u", 3),        # KEYBOARD (1) | POINTER (2)
            "persist_mode": Variant("u", 2), # persistent until revoked
        }
        if self._restore_token:
            dev_opts["restore_token"] = Variant("s", self._restore_token)

        await self._call_request(
            RD_IFACE,
            "SelectDevices",
            "oa{sv}",
            [session_handle, dev_opts],
            options_index=1,
        )

        # 3. SelectSources
        src_opts: dict[str, Variant] = {
            "types": Variant("u", 1),        # MONITOR
            "multiple": Variant("b", False),
            "cursor_mode": Variant("u", 2),  # EMBEDDED cursor
        }
        await self._call_request(
            SC_IFACE,
            "SelectSources",
            "oa{sv}",
            [session_handle, src_opts],
            options_index=1,
        )

        # 4. Start
        start_res = await self._call_request(
            RD_IFACE,
            "Start",
            "osa{sv}",
            [session_handle, "", {}],
            options_index=2,
            timeout=90.0,
        )

        new_token = self._unwrap(start_res.get("restore_token", "")) if "restore_token" in start_res else ""
        if new_token and isinstance(new_token, str):
            self._restore_token = new_token
            if self._on_restore_token:
                try:
                    self._on_restore_token(new_token)
                except Exception as exc:
                    log.warning("Failed to persist restore_token: %s", exc)

        streams = self._unwrap(start_res.get("streams", []))
        if not streams:
            raise PortalError("RemoteDesktop.Start returned no streams")
        first = streams[0]
        self.node_id = int(first[0])
        props = first[1] if len(first) > 1 and isinstance(first[1], dict) else {}
        size = self._unwrap(props.get("size")) if "size" in props else None
        if size and len(size) == 2 and size[0] > 0 and size[1] > 0:
            self.width = int(size[0])
            self.height = int(size[1])
        else:
            self.width = 1920
            self.height = 1080

        # 5. OpenPipeWireRemote
        bus = await self._ensure_bus()
        reply = await bus.call(
            Message(
                destination=PORTAL_BUS,
                path=PORTAL_PATH,
                interface=SC_IFACE,
                member="OpenPipeWireRemote",
                signature="oa{sv}",
                body=[session_handle, {}],
            )
        )
        if reply.message_type == MessageType.ERROR:
            raise PortalError(f"OpenPipeWireRemote failed: {reply.body}")
        if not reply.unix_fds:
            raise PortalError("OpenPipeWireRemote returned no PipeWire fd")
        self._pw_fd = int(reply.unix_fds[0])
        log.info("Portal active: session=%s node_id=%s size=%dx%d", session_handle, self.node_id, self.width, self.height)

    def dup_fd(self) -> int:
        if self._pw_fd is None:
            raise PortalError("Portal session is not active")
        return os.dup(self._pw_fd)

    async def _send_notify(self, member: str, signature: str, body: list[Any]) -> None:
        if not self.is_active:
            return
        bus = await self._ensure_bus()
        try:
            await bus.send(
                Message(
                    destination=PORTAL_BUS,
                    path=PORTAL_PATH,
                    interface=RD_IFACE,
                    member=member,
                    signature=signature,
                    body=body,
                )
            )
        except Exception as exc:
            log.warning("Portal notify %s failed: %s", member, exc)

    async def pointer_abs(self, nx: float, ny: float) -> None:
        if not self._session_handle or self.node_id is None:
            return
        x = max(0.0, min(1.0, float(nx))) * self.width
        y = max(0.0, min(1.0, float(ny))) * self.height
        await self._send_notify(
            "NotifyPointerMotionAbsolute",
            "oa{sv}udd",
            [self._session_handle, {}, int(self.node_id), float(x), float(y)],
        )

    async def pointer_rel(self, dx: float, dy: float) -> None:
        if not self._session_handle:
            return
        await self._send_notify(
            "NotifyPointerMotion",
            "oa{sv}dd",
            [self._session_handle, {}, float(dx), float(dy)],
        )

    async def button(self, btn: str, pressed: bool) -> None:
        if not self._session_handle:
            return
        code = BUTTON_CODES.get(btn, 272)
        await self._send_notify(
            "NotifyPointerButton",
            "oa{sv}iu",
            [self._session_handle, {}, int(code), 1 if pressed else 0],
        )

    async def scroll(self, dx: float, dy: float) -> None:
        if not self._session_handle:
            return
        await self._send_notify(
            "NotifyPointerAxis",
            "oa{sv}dd",
            [self._session_handle, {"finish": Variant("b", True)}, float(dx), float(dy)],
        )
        # Emit discrete steps for apps that rely on wheel ticks.
        if abs(dy) >= 12:
            steps = max(-5, min(5, int(round(dy / 24.0))))
            if steps != 0:
                await self._send_notify(
                    "NotifyPointerAxisDiscrete",
                    "oa{sv}ui",
                    [self._session_handle, {}, 0, steps],
                )

    async def keysym(self, sym: int, pressed: bool) -> None:
        if not self._session_handle:
            return
        await self._send_notify(
            "NotifyKeyboardKeysym",
            "oa{sv}iu",
            [self._session_handle, {}, int(sym), 1 if pressed else 0],
        )

    async def tap_keysym(self, sym: int) -> None:
        await self.keysym(sym, True)
        await self.keysym(sym, False)

    async def close(self) -> None:
        if self._session_handle and self._bus and self._bus.connected:
            try:
                await self._bus.call(
                    Message(
                        destination=PORTAL_BUS,
                        path=self._session_handle,
                        interface=SESSION_IFACE,
                        member="Close",
                    )
                )
            except Exception:
                pass
        self._clear_state()
