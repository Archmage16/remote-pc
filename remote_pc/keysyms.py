from __future__ import annotations

KEY_MAP: dict[str, int] = {
    "Enter": 0xFF0D,
    "Backspace": 0xFF08,
    "Tab": 0xFF09,
    "Escape": 0xFF1B,
    "Delete": 0xFFFF,
    "Insert": 0xFF63,
    "Home": 0xFF50,
    "End": 0xFF57,
    "PageUp": 0xFF55,
    "PageDown": 0xFF56,
    "ArrowLeft": 0xFF51,
    "ArrowUp": 0xFF52,
    "ArrowRight": 0xFF53,
    "ArrowDown": 0xFF54,
    "Left": 0xFF51,
    "Up": 0xFF52,
    "Right": 0xFF53,
    "Down": 0xFF54,
    "Shift": 0xFFE1,
    "ShiftLeft": 0xFFE1,
    "ShiftRight": 0xFFE2,
    "Control": 0xFFE3,
    "ControlLeft": 0xFFE3,
    "ControlRight": 0xFFE4,
    "CapsLock": 0xFFE5,
    "Alt": 0xFFE9,
    "AltLeft": 0xFFE9,
    "AltRight": 0xFFEA,
    "Meta": 0xFFEB,
    "Super": 0xFFEB,
    "OS": 0xFFEB,
    " ": 0x0020,
    "Space": 0x0020,
    "Spacebar": 0x0020,
}

for _n in range(1, 13):
    KEY_MAP[f"F{_n}"] = 0xFFBE + (_n - 1)


def char_to_keysym(ch: str) -> int:
    if ch == "\n" or ch == "\r":
        return 0xFF0D
    if ch == "\t":
        return 0xFF09
    if ch == "\b":
        return 0xFF08
    code = ord(ch)
    if code <= 0xFF:
        return code
    return 0x01000000 + code


def key_to_keysym(key: str) -> int | None:
    if not key:
        return None
    if key in KEY_MAP:
        return KEY_MAP[key]
    if len(key) == 1:
        return char_to_keysym(key)
    return None


def text_to_keysyms(text: str) -> list[int]:
    return [char_to_keysym(ch) for ch in text]
