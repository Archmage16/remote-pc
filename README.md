# Fedora PC — Удалённый доступ через Tailscale

Полный набор способов подключения к Fedora KDE Plasma (Wayland):

1. **Moonlight + Sunshine** (60 FPS, аппаратный H.264/HEVC через AMD VA-API) — самый быстрый вариант для iPhone.
2. **Сайт WebRTC** (`https://<host>.<tailnet>.ts.net`) — полноэкранный рабочий стол прямо в Safari или внутри Telegram Mini App.
3. **Telegram-бот** — скриншоты, статус, блокировка, громкость, сон/перезагрузка, `/cmd`, `/open`, `/get`, `/pin` и приём файлов в `~/Downloads`.
4. **KRdp (RDP)** (`<tailscale-ip>:3389`) — для Windows (`mstsc`), Linux (`Remmina`) и Windows App.
5. **SSH** (`<tailscale-ip>:2222`, ключ Ed25519).

## Первичная установка системных пакетов (один раз с `sudo`)

```bash
cd <path-to-repo> && sudo python3 main.py install-system
```

Ставит: RPM Fusion Free, `mesa-va-drivers-freeworld` (аппаратный энкодер AMD), `libnice-gstreamer1` (для WebRTC), `Sunshine` (COPR `lizardbyte/stable`), правило `uinput` и `setcap cap_sys_admin+p` для захвата Wayland.

После этого выполни от обычного пользователя:

```bash
python3 main.py setup
```

## Основные команды

| Задача | Команда |
|---|---|
| Показать адреса, логины и статусы | `python3 main.py info` |
| JSON-статус сервисов и кодеков | `python3 main.py status` |
| Привязать Moonlight по PIN | `python3 main.py moonlight-pin 1234` |
| Настроить и привязать Telegram-бота | `python3 main.py tg-setup` |
| Тест захвата и кодирования экрана | `python3 main.py selftest` |
| Сменить пароль RDP (и сайта) | `python3 main.py password --web` |
| Перезапустить сервисы | `python3 main.py restart` |
| Показать приватный SSH-ключ | `python3 main.py ssh-key` |
