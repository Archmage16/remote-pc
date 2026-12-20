#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import aiohttp
import gi

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from remote_pc.config import load_config  # noqa: E402
from remote_pc.web import COOKIE_NAME, make_session_token  # noqa: E402

gi.require_version("Gst", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstSdp", "1.0")
gi.require_version("GLib", "2.0")

from gi.repository import GLib, Gst, GstSdp, GstWebRTC  # noqa: E402

BASE = "http://127.0.0.1:8080"
WS_URL = "ws://127.0.0.1:8080/ws"


async def run_probe(user: str | None = None, password: str | None = None, collect_s: float = 5.0) -> dict[str, Any]:
    Gst.init(None)
    glib_loop = GLib.MainLoop()
    glib_thread = threading.Thread(target=glib_loop.run, daemon=True)
    glib_thread.start()

    loop = asyncio.get_running_loop()
    out_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    connected_evt = asyncio.Event()
    result: dict[str, Any] = {
        "encoder": None,
        "connected": False,
        "decoded_frames": 0,
        "elapsed_s": 0.0,
        "error": None,
    }

    pipe = Gst.Pipeline.new("rx-probe")
    rx = Gst.ElementFactory.make("webrtcbin", "rx")
    rx.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
    pipe.add(rx)

    def send_ts(obj: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(out_q.put_nowait, obj)

    def on_ice(_el: Gst.Element, mline: int, cand: str) -> None:
        send_ts({"t": "ice", "mline": int(mline), "candidate": cand})

    def on_state(_el: Gst.Element, _pspec: Any) -> None:
        st = rx.get_property("connection-state")
        if st == GstWebRTC.WebRTCPeerConnectionState.CONNECTED:
            loop.call_soon_threadsafe(connected_evt.set)

    def on_pad_added(_el: Gst.Element, pad: Gst.Pad) -> None:
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or "application/x-rtp" not in caps.to_string():
            return
        depay = Gst.ElementFactory.make("rtph264depay", None)
        parse = Gst.ElementFactory.make("h264parse", None)
        dec = Gst.ElementFactory.make("decodebin", None)
        sink = Gst.ElementFactory.make("fakesink", "sink")
        sink.set_property("sync", False)
        for el in (depay, parse, dec, sink):
            pipe.add(el)
        depay.link(parse)
        parse.link(dec)

        def on_dec_pad(_d: Gst.Element, dpad: Gst.Pad) -> None:
            spad = sink.get_static_pad("sink")
            if not spad.is_linked():
                dpad.link(spad)

        dec.connect("pad-added", on_dec_pad)

        def probe(_p: Gst.Pad, _info: Any) -> Gst.PadProbeReturn:
            result["decoded_frames"] += 1
            return Gst.PadProbeReturn.OK

        sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, probe)
        for el in (depay, parse, dec, sink):
            el.sync_state_with_parent()
        pad.link(depay.get_static_pad("sink"))

    rx.connect("on-ice-candidate", on_ice)
    rx.connect("notify::connection-state", on_state)
    rx.connect("pad-added", on_pad_added)

    def handle_offer(sdp_text: str) -> bool:
        res, sdp_msg = GstSdp.SDPMessage.new_from_text(sdp_text)
        if res != GstSdp.SDPResult.OK:
            result["error"] = f"SDP parse failed: {res}"
            return False
        offer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.OFFER, sdp_msg)
        p = Gst.Promise.new()
        rx.emit("set-remote-description", offer, p)
        p.wait()

        def on_answer(pr: Gst.Promise, _el: Gst.Element, _d: Any) -> None:
            pr.wait()
            reply = pr.get_reply()
            ans = reply.get_value("answer")
            p2 = Gst.Promise.new()
            rx.emit("set-local-description", ans, p2)
            send_ts({"t": "answer", "sdp": ans.sdp.as_text()})

        ap = Gst.Promise.new_with_change_func(on_answer, rx, None)
        rx.emit("create-answer", None, ap)
        return False

    def handle_ice(mline: int, cand: str) -> bool:
        if cand and ".local" not in cand:
            rx.emit("add-ice-candidate", int(mline), cand)
        return False

    pipe.set_state(Gst.State.PLAYING)

    cookies: dict[str, str] = {}
    if not password:
        cfg = load_config()
        web_user = user or str(cfg.get("web_user") or "user")
        cookies[COOKIE_NAME] = make_session_token(str(cfg["session_secret"]), web_user)

    try:
        async with aiohttp.ClientSession(cookies=cookies, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
            if password:
                async with session.post(f"{BASE}/api/login", json={"username": user, "password": password}) as r:
                    assert r.status == 200, f"Login failed: {r.status}"

            async with session.ws_connect(WS_URL, max_msg_size=4 * 1024 * 1024) as ws:
                async def sender() -> None:
                    while True:
                        item = await out_q.get()
                        if item is None or ws.closed:
                            break
                        await ws.send_str(json.dumps(item))

                async def receiver() -> None:
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        data = json.loads(msg.data)
                        t = data.get("t")
                        if t == "info":
                            result["encoder"] = data.get("encoder")
                        elif t == "offer":
                            GLib.idle_add(handle_offer, data["sdp"])
                        elif t == "ice":
                            GLib.idle_add(handle_ice, int(data.get("mline", 0)), str(data.get("candidate", "")))
                        elif t == "error":
                            result["error"] = data.get("msg")

                stask = asyncio.create_task(sender())
                rtask = asyncio.create_task(receiver())

                try:
                    await asyncio.wait_for(connected_evt.wait(), timeout=10.0)
                    result["connected"] = True
                except asyncio.TimeoutError:
                    result["error"] = result["error"] or "WebRTC connection timeout"
                    out_q.put_nowait(None)
                    stask.cancel()
                    rtask.cancel()
                    return result

                t0 = time.monotonic()
                for _ in range(3):
                    await ws.send_str(json.dumps({"t": "rel", "dx": 3, "dy": 0}))
                    await asyncio.sleep(0.2)
                    await ws.send_str(json.dumps({"t": "rel", "dx": -3, "dy": 0}))
                    await asyncio.sleep(0.2)

                rem = max(0.0, collect_s - (time.monotonic() - t0))
                if rem > 0:
                    await asyncio.sleep(rem)
                result["elapsed_s"] = round(time.monotonic() - t0, 2)

                out_q.put_nowait(None)
                stask.cancel()
                rtask.cancel()
                await asyncio.gather(stask, rtask, return_exceptions=True)
    finally:
        pipe.set_state(Gst.State.NULL)
        glib_loop.quit()

    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="End-to-end WebRTC receiving probe")
    parser.add_argument("--user", help="Web username (optional when using local config.json)")
    parser.add_argument("--password", help="Web password (omit to mint a local session cookie from config.json)")
    parser.add_argument("--duration", type=float, default=5.0, help="Frame collection duration in seconds")
    args = parser.parse_args()

    res = asyncio.run(run_probe(user=args.user, password=args.password, collect_s=args.duration))
    print(json.dumps(res, ensure_ascii=False))
    if not res["connected"] or res["decoded_frames"] < 10:
        sys.exit(1)
