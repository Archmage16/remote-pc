from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import PROJECT_DIR


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)


def _tail(text: str, lines: int = 12) -> str:
    parts = [ln for ln in text.strip().splitlines() if ln.strip()]
    return "\n".join(parts[-lines:])


def _step(title: str, fn) -> bool:
    print(f"==> {title} ...", flush=True)
    try:
        ok, msg = fn()
    except Exception as exc:
        ok, msg = False, str(exc)
    status = "OK" if ok else "FAIL"
    print(f"[{status}] {title}" + (f": {msg}" if msg else ""), flush=True)
    return ok


def _install_rpmfusion() -> tuple[bool, str]:
    chk = _run(["rpm", "-q", "rpmfusion-free-release"])
    if chk.returncode == 0:
        return True, f"already installed ({chk.stdout.strip()})"
    ver = _run(["rpm", "-E", "%fedora"]).stdout.strip() or "45"
    url = f"https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-{ver}.noarch.rpm"
    res = _run(["dnf", "install", "-y", url])
    if res.returncode == 0:
        return True, "installed"
    return False, _tail(res.stderr or res.stdout)


def _install_mesa_freeworld() -> tuple[bool, str]:
    res = _run(["dnf", "install", "-y", "mesa-va-drivers-freeworld"])
    if res.returncode == 0:
        return True, "installed"
    first_err = _tail(res.stderr or res.stdout, 6)
    swap = _run(["dnf", "swap", "-y", "mesa-va-drivers", "mesa-va-drivers-freeworld"])
    if swap.returncode == 0:
        return True, "swapped"
    return False, f"install failed:\n{first_err}\nswap failed:\n{_tail(swap.stderr or swap.stdout, 8)}"


def _install_libnice_gst() -> tuple[bool, str]:
    res = _run(["dnf", "install", "-y", "libnice-gstreamer1"])
    if res.returncode == 0:
        return True, "installed"
    return False, _tail(res.stderr or res.stdout)


def _install_sunshine() -> tuple[bool, str]:
    c_res = _run(["dnf", "copr", "enable", "-y", "lizardbyte/stable"])
    if c_res.returncode != 0:
        return False, f"copr enable failed:\n{_tail(c_res.stderr or c_res.stdout)}"
    i_res = _run(["dnf", "install", "-y", "Sunshine"])
    if i_res.returncode == 0:
        return True, "installed"
    return False, f"Sunshine install failed:\n{_tail(i_res.stderr or i_res.stdout)}"


def _configure_uinput() -> tuple[bool, str]:
    rule_path = Path("/etc/udev/rules.d/60-sunshine.rules")
    rule_path.write_text(
        'KERNEL=="uinput", SUBSYSTEM=="misc", OPTIONS+="static_node=uinput", TAG+="uaccess"\n',
        encoding="utf-8",
    )
    mod_path = Path("/etc/modules-load.d/uinput.conf")
    mod_path.write_text("uinput\n", encoding="utf-8")

    msgs = []
    for cmd in (
        ["udevadm", "control", "--reload-rules"],
        ["udevadm", "trigger", "--property-match=DEVNAME=/dev/uinput"],
        ["modprobe", "uinput"],
    ):
        r = _run(cmd)
        if r.returncode != 0:
            msgs.append(f"{' '.join(cmd)} -> {r.stderr.strip() or r.returncode}")
    if msgs:
        return False, "; ".join(msgs)
    return True, f"wrote {rule_path} and {mod_path}"


def _setcap_sunshine() -> tuple[bool, str]:
    binary = shutil.which("sunshine")
    if not binary:
        return False, "sunshine binary not found in PATH"
    resolved = os.path.realpath(binary)
    sc = _run(["setcap", "cap_sys_admin+p", resolved])
    if sc.returncode != 0:
        return False, f"setcap failed on {resolved}: {sc.stderr.strip()}"
    gc = _run(["getcap", resolved])
    return True, (gc.stdout or gc.stderr).strip()


def run_install_system() -> int:
    if os.geteuid() != 0:
        print(
            "Этот шаг требует root. Запустите:\n"
            f"  cd {PROJECT_DIR} && sudo python3 main.py install-system",
            file=sys.stderr,
        )
        return 1

    results = {
        "rpmfusion-free": _step("1/6 RPM Fusion Free repository", _install_rpmfusion),
        "mesa-va-drivers-freeworld": _step("2/6 mesa-va-drivers-freeworld (AMD VA-API encode)", _install_mesa_freeworld),
        "libnice-gstreamer1": _step("3/6 libnice-gstreamer1 (WebRTC ICE)", _install_libnice_gst),
        "Sunshine": _step("4/6 LizardByte Sunshine (COPR lizardbyte/stable)", _install_sunshine),
        "uinput": _step("5/6 uinput udev rule & kernel module", _configure_uinput),
        "setcap": _step("6/6 setcap cap_sys_admin+p on sunshine", _setcap_sunshine),
    }

    print("\n=== Итоговая проверка ===", flush=True)
    va = _run(["vainfo"])
    enc_lines = [ln.strip() for ln in (va.stdout + "\n" + va.stderr).splitlines() if "EncSlice" in ln]
    print("vainfo EncSlice:", len(enc_lines))
    for ln in enc_lines[:10]:
        print(" ", ln)

    for el in ("nicesrc", "vah264enc", "vapostproc", "webrtcbin"):
        gr = _run(["gst-inspect-1.0", "--exists", el])
        print(f"gst {el}: {'OK' if gr.returncode == 0 else 'MISSING'}")

    sun = shutil.which("sunshine")
    if sun:
        gc = _run(["getcap", os.path.realpath(sun)])
        print("sunshine getcap:", (gc.stdout or gc.stderr).strip())
    else:
        print("sunshine: NOT FOUND")

    failed = [k for k, v in results.items() if not v]
    if failed:
        print("\nШаги с ошибками:", ", ".join(failed), file=sys.stderr)
        return 1
    print("\nВсе шаги выполнены успешно! Вернитесь к своему пользователю и выполните: python3 main.py setup")
    return 0
