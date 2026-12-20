from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstSdp", "1.0")
gi.require_version("GLib", "2.0")

from gi.repository import GLib, Gst, GstSdp, GstWebRTC  # noqa: E402

log = logging.getLogger("remote_pc.stream")

PRESETS: dict[str, dict[str, int | None]] = {
    "eco": {"width": 960, "height": 540, "kbps": 2500},
    "fast": {"width": 1280, "height": 720, "kbps": 6000},
    "hd": {"width": None, "height": None, "kbps": 12000},
}

_gst_lock = threading.Lock()
_glib_loop: GLib.MainLoop | None = None
_glib_thread: threading.Thread | None = None


def ensure_gst() -> GLib.MainLoop:
    global _glib_loop, _glib_thread
    with _gst_lock:
        if _glib_loop is None:
            Gst.init(None)
            _glib_loop = GLib.MainLoop()
            _glib_thread = threading.Thread(target=_glib_loop.run, name="glib-gst-loop", daemon=True)
            _glib_thread.start()
        return _glib_loop


def has_va_encoder() -> bool:
    ensure_gst()
    return (
        Gst.ElementFactory.find("vah264enc") is not None
        and Gst.ElementFactory.find("vapostproc") is not None
    )


def has_webrtc_nice() -> bool:
    ensure_gst()
    return (
        Gst.ElementFactory.find("webrtcbin") is not None
        and Gst.ElementFactory.find("nicesrc") is not None
    )


def _build_encoder_chain(
    fd: int,
    node_id: int,
    preset: str,
    use_va: bool,
    profile: str = "constrained-baseline",
) -> tuple[str, str]:
    p = PRESETS.get(preset, PRESETS["fast"])
    w, h, kbps = p["width"], p["height"], int(p["kbps"] or 6000)
    size_caps = f",width={w},height={h}" if w and h else ""

    src = (
        f"pipewiresrc fd={fd} path={node_id} do-timestamp=true keepalive-time=500 "
        f"! queue leaky=downstream max-size-buffers=2"
    )
    if use_va:
        enc = (
            f"{src} ! vapostproc ! video/x-raw(memory:VAMemory),format=NV12{size_caps} "
            f"! vah264enc rate-control=cbr bitrate={kbps} key-int-max=120 b-frames=0 target-usage=7 "
            f"! video/x-h264,profile={profile}"
        )
        return enc, "vah264enc"

    bps = kbps * 1000
    enc = (
        f"{src} ! videoconvert ! videoscale ! video/x-raw,format=I420{size_caps} "
        f"! openh264enc usage-type=screen complexity=low rate-control=bitrate bitrate={bps} gop-size=120 "
        f"! video/x-h264,profile={profile}"
    )
    return enc, "openh264enc"


def _build_webrtc_pipeline(
    fd: int,
    node_id: int,
    preset: str,
    use_va: bool,
    profile: str = "constrained-baseline",
) -> tuple[str, str]:
    enc, enc_name = _build_encoder_chain(fd, node_id, preset, use_va, profile)
    full = (
        f"{enc} ! h264parse config-interval=-1 "
        f"! rtph264pay config-interval=-1 aggregate-mode=zero-latency pt=96 "
        f"! application/x-rtp,media=video,encoding-name=H264,payload=96,clock-rate=90000 "
        f"! webrtcbin name=webrtc bundle-policy=max-bundle latency=0"
    )
    return full, enc_name


def run_selftest(
    fd: int,
    node_id: int,
    preset: str = "fast",
    duration: float = 3.0,
    src_width: int = 0,
    src_height: int = 0,
) -> dict[str, Any]:
    ensure_gst()
    attempts: list[tuple[bool, str]] = []
    if has_va_encoder():
        attempts.append((True, "constrained-baseline"))
        attempts.append((True, "main"))
    attempts.append((False, "constrained-baseline"))

    last_error = ""
    for use_va, profile in attempts:
        cur_fd = os.dup(fd)
        enc_chain, enc_name = _build_encoder_chain(cur_fd, node_id, preset, use_va, profile)
        desc = f"{enc_chain} ! fakesink name=sink sync=false"
        frames = 0
        bus_err: list[str] = []
        pipe: Gst.Pipeline | None = None
        try:
            pipe = Gst.parse_launch(desc)
            sink = pipe.get_by_name("sink")
            pad = sink.get_static_pad("sink")

            def _probe(_pad, _info):
                nonlocal frames
                frames += 1
                return Gst.PadProbeReturn.OK

            pad.add_probe(Gst.PadProbeType.BUFFER, _probe)

            bus = pipe.get_bus()
            ret = pipe.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("Pipeline failed to enter PLAYING")

            deadline = time.monotonic() + duration
            while time.monotonic() < deadline:
                msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
                if msg:
                    if msg.type == Gst.MessageType.ERROR:
                        err, dbg = msg.parse_error()
                        bus_err.append(f"{err.message} ({dbg or ''})")
                    break

            if bus_err:
                last_error = "; ".join(bus_err)
                log.warning("Selftest attempt %s/%s failed: %s", enc_name, profile, last_error)
                continue

            return {
                "encoder": enc_name,
                "profile": profile,
                "preset": preset,
                "frames": frames,
                "width": src_width,
                "height": src_height,
                "node_id": node_id,
                "error": None,
            }
        except Exception as exc:
            last_error = str(exc)
            log.warning("Selftest attempt %s/%s error: %s", enc_name, profile, last_error)
        finally:
            if pipe is not None:
                pipe.set_state(Gst.State.NULL)
            try:
                os.close(cur_fd)
            except OSError:
                pass

    return {
        "encoder": None,
        "frames": 0,
        "width": src_width,
        "height": src_height,
        "node_id": node_id,
        "error": last_error or "All encoder pipelines failed",
    }


class WebRTCSession:
    def __init__(
        self,
        fd: int,
        node_id: int,
        send_json: Callable[[dict[str, Any]], None],
        preset: str = "fast",
    ) -> None:
        ensure_gst()
        self._base_fd = fd
        self._cur_fd: int | None = None
        self._node_id = node_id
        self._send_json = send_json
        self._preset = preset if preset in PRESETS else "fast"
        self._pipeline: Gst.Pipeline | None = None
        self._webrtc: Gst.Element | None = None
        self._stopped = False
        self._use_va = has_va_encoder()
        self._profile = "constrained-baseline"
        self._retried_main = False
        self._fell_back_cpu = False
        self.encoder_name: str = "vah264enc" if self._use_va else "openh264enc"

    def start(self) -> None:
        GLib.idle_add(self._start_in_glib)

    def _close_cur_fd(self) -> None:
        if self._cur_fd is not None:
            try:
                os.close(self._cur_fd)
            except OSError:
                pass
            self._cur_fd = None

    def _start_in_glib(self) -> bool:
        if self._stopped:
            return False
        if not has_webrtc_nice():
            self._send_json(
                {
                    "t": "error",
                    "msg": "Не установлен libnice-gstreamer1. Выполните: sudo python3 main.py install-system",
                }
            )
            return False

        self._destroy_pipeline()
        self._cur_fd = os.dup(self._base_fd)
        desc, enc_name = _build_webrtc_pipeline(
            self._cur_fd,
            self._node_id,
            self._preset,
            self._use_va,
            self._profile,
        )
        self.encoder_name = enc_name
        log.info("Starting WebRTC pipeline: enc=%s profile=%s preset=%s", enc_name, self._profile, self._preset)

        try:
            pipe = Gst.parse_launch(desc)
        except Exception as exc:
            log.error("Gst.parse_launch failed: %s", exc)
            self._handle_pipeline_failure(str(exc))
            return False

        self._pipeline = pipe
        webrtc = pipe.get_by_name("webrtc")
        self._webrtc = webrtc
        webrtc.connect("on-negotiation-needed", self._on_negotiation_needed)
        webrtc.connect("on-ice-candidate", self._on_ice_candidate)

        bus = pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)

        ret = pipe.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            log.error("Pipeline failed to enter PLAYING")
            self._handle_pipeline_failure("Pipeline failed to enter PLAYING")
            return False

        self._send_json({"t": "info", "encoder": self.encoder_name, "preset": self._preset})
        return False

    def _handle_pipeline_failure(self, err_msg: str) -> None:
        if self._stopped:
            return
        self._destroy_pipeline()
        if self._use_va and not self._retried_main:
            self._retried_main = True
            self._profile = "main"
            log.warning("Retrying VA pipeline with profile=main after error: %s", err_msg)
            self._start_in_glib()
            return
        if self._use_va and not self._fell_back_cpu:
            self._fell_back_cpu = True
            self._use_va = False
            self._profile = "constrained-baseline"
            log.warning("Falling back to openh264enc CPU pipeline after error: %s", err_msg)
            self._start_in_glib()
            return
        self._send_json({"t": "error", "msg": f"Ошибка видеопотока: {err_msg}"})

    def _on_bus_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            text = f"{err.message} ({dbg or ''})"
            log.error("GStreamer error: %s", text)
            self._handle_pipeline_failure(text)
        elif msg.type == Gst.MessageType.EOS:
            log.info("GStreamer EOS")

    def _on_negotiation_needed(self, element: Gst.Element) -> None:
        promise = Gst.Promise.new_with_change_func(self._on_offer_created, element, None)
        element.emit("create-offer", None, promise)

    def _on_offer_created(self, promise: Gst.Promise, element: Gst.Element, _data: Any) -> None:
        if self._stopped:
            return
        promise.wait()
        reply = promise.get_reply()
        if reply is None:
            log.error("create-offer returned empty reply")
            return
        offer = reply.get_value("offer")
        if offer is None:
            log.error("create-offer returned no offer")
            return
        set_promise = Gst.Promise.new()
        element.emit("set-local-description", offer, set_promise)
        sdp_text = offer.sdp.as_text()
        self._send_json({"t": "offer", "sdp": sdp_text})

    def _on_ice_candidate(self, _element: Gst.Element, mline_index: int, candidate: str) -> None:
        if self._stopped:
            return
        self._send_json({"t": "ice", "mline": int(mline_index), "candidate": candidate})

    def set_remote_answer(self, sdp_text: str) -> None:
        def _apply() -> bool:
            if self._stopped or self._webrtc is None:
                return False
            res, sdp_msg = GstSdp.SDPMessage.new_from_text(sdp_text)
            if res != GstSdp.SDPResult.OK:
                log.error("Failed to parse remote SDP answer: %s", res)
                return False
            answer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, sdp_msg)
            promise = Gst.Promise.new()
            self._webrtc.emit("set-remote-description", answer, promise)
            return False

        GLib.idle_add(_apply)

    def add_ice_candidate(self, mline_index: int, candidate: str) -> None:
        if not candidate or ".local" in candidate:
            # Safari hides local host candidates behind mDNS (.local); rely on peer-reflexive.
            return

        def _apply() -> bool:
            if self._stopped or self._webrtc is None:
                return False
            try:
                self._webrtc.emit("add-ice-candidate", int(mline_index), candidate)
            except Exception as exc:
                log.debug("add-ice-candidate ignored (%s): %s", candidate, exc)
            return False

        GLib.idle_add(_apply)

    def _destroy_pipeline(self) -> None:
        if self._pipeline is not None:
            bus = self._pipeline.get_bus()
            if bus is not None:
                bus.remove_signal_watch()
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None
            self._webrtc = None
        self._close_cur_fd()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        done = threading.Event()

        def _cleanup() -> bool:
            try:
                self._destroy_pipeline()
                if self._base_fd is not None:
                    try:
                        os.close(self._base_fd)
                    except OSError:
                        pass
                    self._base_fd = -1
            finally:
                done.set()
            return False

        GLib.idle_add(_cleanup)
        done.wait(timeout=3.0)
