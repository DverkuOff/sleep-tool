#!/usr/bin/env python3
"""Sleep Tool: переключатель `pmset -a disablesleep 0/1` в строке меню macOS."""

import fcntl
import getpass
import ipaddress
import json
import logging
import math
import os
import plistlib
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import objc
from AppKit import (
    NSAlert,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSImage,
    NSMenu,
    NSMenuItem,
    NSStatusBar,
    NSVariableStatusItemLength,
)
from Foundation import NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer
from PyObjCTools import AppHelper

HERE = Path(__file__).resolve().parent
ICON_ON = str(HERE / "icons" / "on.pdf")
ICON_OFF = str(HERE / "icons" / "off.pdf")

PMSET = "/usr/bin/pmset"
CAFFEINATE = "/usr/bin/caffeinate"
PFCTL = "/sbin/pfctl"
PF_ANCHOR = "com.apple/sleep-tool"  # подъякорь: /etc/pf.conf уже подключает com.apple/*
PF_RULES = "/etc/sleep-tool/pf.conf"
CLAUDE_NETS = ["160.79.104.0/23", "2607:6bc0::/48"]  # сеть Anthropic, сюда смотрят claude.ai и api.anthropic.com
CLAUDE_HOSTS = ["claude.ai", "api.anthropic.com", "anthropic.com", "claude.com"]
PROBE_IP = "160.79.104.10"  # claude.ai и api.anthropic.com
TUNNELS = " ".join(f"utun{i}" for i in range(64))  # VPN на macOS ходят через utun*
IP_BOUND_IF = 25  # опция сокета macOS: отправлять только через этот интерфейс
SUDOERS_FILE = "/etc/sudoers.d/sleep-tool"
LABEL = "com.chill.sleep-tool"
AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "sleep-tool"
SETTINGS_FILE = SUPPORT_DIR / "settings.json"
LOG_FILE = Path.home() / "Library" / "Logs" / "sleep-tool.log"

logging.basicConfig(filename=LOG_FILE, level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("sleep-tool")

POLL_SECONDS = 2
DURATIONS = [
    ("15 минут", 15 * 60),
    ("30 минут", 30 * 60),
    ("1 час", 60 * 60),
    ("2 часа", 2 * 60 * 60),
    ("5 часов", 5 * 60 * 60),
]

CANCELLED = "cancelled"


# --- pmset ---------------------------------------------------------------

def sleep_disabled() -> bool:
    out = subprocess.run([PMSET, "-g"], capture_output=True, text=True).stdout
    m = re.search(r"^\s*SleepDisabled\s+(\d)", out, re.MULTILINE)
    return bool(m and m.group(1) == "1")


def run_as_admin(shell_cmd: str, prompt: str):
    """Запускает команду от root через системный диалог пароля.
    Возвращает None при успехе, CANCELLED при отмене или текст ошибки."""
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
    script = (f'do shell script "{esc(shell_cmd)}" '
              f'with prompt "{esc(prompt)}" with administrator privileges')
    r = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True)
    log.info("admin %r -> code %s %s", shell_cmd[:60], r.returncode, r.stderr.strip())
    if r.returncode == 0:
        return None
    if "-128" in r.stderr:
        return CANCELLED
    return r.stderr.strip() or "osascript завершился с ошибкой"


def run_root(cmds, prompt):
    """Команды от root: без пароля через правило sudoers, иначе через окно пароля."""
    prefix = ""
    if os.path.exists(SUDOERS_FILE):
        if all(subprocess.run(["/usr/bin/sudo", "-n", *c], capture_output=True).returncode == 0
               for c in cmds):
            return None
        prefix = sudoers_install_cmd() + " && "  # правило из старой версии: обновим заодно
    return run_as_admin(prefix + " && ".join(shlex.join(c) for c in cmds), prompt)


def set_sleep_disabled(on: bool):
    action = "запретить" if on else "разрешить"
    return run_root([[PMSET, "-a", "disablesleep", "1" if on else "0"]],
                    f"Sleep Tool хочет {action} сон Mac.")


# --- caffeinate -di: экран не гаснет ------------------------------------

def start_caffeinate():
    # -d: экран не гаснет, -i: Mac не уходит в сон от бездействия.
    # -w: caffeinate сам завершится, если Sleep Tool упадёт или закроется.
    return subprocess.Popen([CAFFEINATE, "-d", "-i", "-w", str(os.getpid())],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_settings(**changes):
    data = load_settings() | changes
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(data, indent=2))


# --- Claude только через VPN (pf) ---------------------------------------
# Правило файрвола: к адресам Claude можно только через utun* (VPN), через
# Wi-Fi и кабель соединение сразу обрывается. Работает в ядре, поэтому держится,
# даже если Sleep Tool закрыт. После перезагрузки его заново ставит приложение.

def claude_addresses():
    nets = [ipaddress.ip_network(n) for n in CLAUDE_NETS]
    extra = set()
    for host in CLAUDE_HOSTS:  # на случай, если Anthropic добавит адреса вне своей сети
        try:
            infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except OSError:
            continue
        for info in infos:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
            # 198.18.x.x и прочие частные: подставные адреса VPN в режиме fake-ip
            if ip.is_global and not any(ip in n for n in nets):
                extra.add(str(ip))
    return CLAUDE_NETS + sorted(extra)


def pf_rules_text():
    return (
        "# Sleep Tool: Claude только через VPN\n"
        f"table <claude> const {{ {', '.join(claude_addresses())} }}\n"
        f"pass out quick on {{ {TUNNELS} }} to <claude>\n"
        "block return out quick to <claude>\n"
    )


def block_claude_on():
    load = [PFCTL, "-a", PF_ANCHOR, "-f", PF_RULES]
    if os.path.exists(PF_RULES) and os.path.exists(SUDOERS_FILE):
        if subprocess.run(["/usr/bin/sudo", "-n", *load], capture_output=True).returncode == 0:
            subprocess.run(["/usr/bin/sudo", "-n", PFCTL, "-E"], capture_output=True)  # pf мог быть выключен
            return None
    # С паролем: заново кладём правила в файл root (без пароля его не подменить),
    # обновляем правило sudoers, если оно есть, включаем pf и грузим правила.
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write(pf_rules_text())
    try:
        cmd = (f"/bin/mkdir -p {os.path.dirname(PF_RULES)} && /usr/bin/install -m 0644 "
               f"-o root -g wheel {shlex.quote(f.name)} {PF_RULES} && ")
        if os.path.exists(SUDOERS_FILE):
            cmd += sudoers_install_cmd() + " && "
        cmd += f"{{ {PFCTL} -E 2>/dev/null; true; }} && {shlex.join(load)}"
        return run_as_admin(cmd, "Sleep Tool хочет блокировать Claude, когда нет VPN.")
    finally:
        os.unlink(f.name)


def block_claude_off():
    return run_root([[PFCTL, "-a", PF_ANCHOR, "-F", "all"]],
                    "Sleep Tool хочет выключить блокировку Claude без VPN.")


def boot_id():
    return subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                          capture_output=True, text=True).stdout.split(",")[0]


def claude_route():
    """Через какой интерфейс сейчас пошёл бы трафик к Claude."""
    out = subprocess.run(["/sbin/route", "-n", "get", PROBE_IP], capture_output=True, text=True).stdout
    m = re.search(r"interface:\s*(\S+)", out)
    return m.group(1) if m else None


def physical_interface():
    """Основной интерфейс без VPN: en0 и т. п. из `scutil --nwi`."""
    out = subprocess.run(["/usr/sbin/scutil", "--nwi"], capture_output=True, text=True).stdout
    m = re.search(r"Network interfaces:(.*)", out)
    for name in (m.group(1).split() if m else []):
        if not name.startswith(("utun", "ipsec", "ppp", "lo")):
            return name
    return None


def probe(iface=None):
    """TCP-соединение с Claude: 'open', 'blocked' или текст ошибки. TLS не открываем."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(4)
        if iface:
            s.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, socket.if_nametoindex(iface))
        try:
            s.connect((PROBE_IP, 443))
            return "open"
        except (ConnectionRefusedError, PermissionError):
            return "blocked"
        except TimeoutError:
            return "нет ответа"
        except OSError as e:
            return "blocked" if e.errno in (13, 65) else e.strerror  # EACCES, EHOSTUNREACH


def run_block_test():
    iface = physical_interface()
    direct = probe(iface) if iface else None
    route = claude_route()
    via = probe() if route and route.startswith("utun") else None
    lines = []
    if direct is None:
        lines.append("Напрямую: не нашёл Wi-Fi или кабель, проверить нельзя.")
    elif direct == "blocked":
        lines.append(f"✅ Напрямую через {iface}: заблокировано. Без VPN Claude не откроется.")
    elif direct == "open":
        lines.append(f"❌ Напрямую через {iface}: Claude доступен. Блокировка не работает.")
    else:
        lines.append(f"Напрямую через {iface}: {direct}.")
    if via is None:
        lines.append(f"VPN сейчас нет (трафик идёт через {route or '?'}), поэтому Claude недоступен.")
    elif via == "open":
        lines.append(f"✅ Через VPN ({route}): Claude доступен.")
    else:
        lines.append(f"⚠️ Через VPN ({route}): {'заблокировано' if via == 'blocked' else via}.")
    ok = direct == "blocked"
    log.info("block test: direct via %s = %s, via %s = %s", iface, direct, route, via)
    return ("Блокировка работает" if ok else "Блокировка не сработала"), "\n\n".join(lines)


# --- правило sudoers (чтобы не спрашивать пароль) -----------------------

ROOT_COMMANDS = [
    f"{PMSET} -a disablesleep 0", f"{PMSET} -a disablesleep 1",
    f"{PFCTL} -E", f"{PFCTL} -a {PF_ANCHOR} -f {PF_RULES}", f"{PFCTL} -a {PF_ANCHOR} -F all",
]


def sudoers_install_cmd():
    user = getpass.getuser()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
        raise ValueError(f"Странное имя пользователя: {user!r}")
    rule = f"{user} ALL=(root) NOPASSWD: " + ", ".join(ROOT_COMMANDS)
    return (f"( t=$(/usr/bin/mktemp) && echo '{rule}' > \"$t\" "
            f"&& /usr/sbin/visudo -cqf \"$t\" "
            f"&& /usr/bin/install -m 0440 -o root -g wheel \"$t\" {SUDOERS_FILE}; "
            f"r=$?; /bin/rm -f \"$t\"; exit $r )")


def install_sudoers():
    try:
        cmd = sudoers_install_cmd()
    except ValueError as e:
        return str(e)
    return run_as_admin(cmd, "Sleep Tool хочет переключать сон без пароля.")


def remove_sudoers():
    return run_as_admin(f"/bin/rm -f {SUDOERS_FILE}", "Sleep Tool хочет снова спрашивать пароль.")


# --- запуск через launchd ------------------------------------------------
# Приложение всегда стартует как агент launchd. Если запускать Python из
# скрипта внутри .app, macOS 26 прячет иконку в строке меню.

def write_agent(run_at_load: bool):
    AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    AGENT_PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve())],
        "RunAtLoad": run_at_load,
        "KeepAlive": {"SuccessfulExit": False},  # перезапуск после падения, но не после «Выход»
        "ProcessType": "Interactive",
        "StandardOutPath": str(LOG_FILE),
        "StandardErrorPath": str(LOG_FILE),
    }))


def login_item_enabled() -> bool:
    try:
        return bool(plistlib.loads(AGENT_PLIST.read_bytes()).get("RunAtLoad"))
    except (OSError, plistlib.InvalidFileException):
        return False


def set_login_item(enabled: bool):
    # launchd перечитает файл при следующем входе, текущий процесс не трогаем.
    write_agent(enabled)


# --- приложение ----------------------------------------------------------

def fmt_left(seconds: float) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} ч {m} мин"
    return f"{h} ч" if h else f"{m} мин"


def load_icon(path):
    img = NSImage.alloc().initWithContentsOfFile_(path)
    img.setSize_((20, 20))
    img.setTemplate_(True)  # macOS сама красит под светлую и тёмную строку меню
    return img


class SleepTool(NSObject):
    # Здесь чистый PyObjC, а не rumps: в macOS 26 иконка rumps не получала
    # места в строке меню (окно высотой 0), а эта показывается.
    def applicationDidFinishLaunching_(self, _):
        self.state = None   # True: сон запрещён
        self.until = None   # time.time(), когда закончится сессия на время
        self.busy = False
        self.caff = None    # процесс caffeinate, пока включено «Не гасить экран»
        self.block = bool(load_settings().get("block_claude"))
        self.route = None   # интерфейс до Claude: utun* значит VPN
        self.img_on = load_icon(ICON_ON)
        self.img_off = load_icon(ICON_OFF)

        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.item.setAutosaveName_("SleepTool")
        self.item.button().setToolTip_("Sleep Tool")
        self.build_menu()
        if load_settings().get("keep_display_on"):
            self.set_display(True)  # галочка переживает перезапуск
        if self.block and load_settings().get("block_boot") != boot_id():
            self.set_block(True)    # после перезагрузки правило файрвола надо поставить заново
        self.refresh()

        timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            POLL_SECONDS, self, "tick:", None, True)
        NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
        log.info("started, sleep disabled: %s", self.state)
        AppHelper.callLater(2, self.log_placement)

    @objc.python_method
    def log_placement(self):
        f = self.item.button().window().frame()
        log.info("menu bar icon at x=%d, size %dx%d (0 height = hidden by macOS)",
                 f.origin.x, f.size.width, f.size.height)

    @objc.python_method
    def add_item(self, menu, title, action=None, key=""):
        it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
        if action:
            it.setTarget_(self)
        menu.addItem_(it)
        return it

    @objc.python_method
    def build_menu(self):
        menu = NSMenu.alloc().init()
        menu.setDelegate_(self)
        self.status_item = self.add_item(menu, "")  # без action: серая строка-заголовок
        menu.addItem_(NSMenuItem.separatorItem())
        self.toggle_item = self.add_item(menu, "", "toggle:")

        timed = NSMenu.alloc().init()
        for title, secs in DURATIONS:
            self.add_item(timed, title, "timed:").setTag_(secs)
        self.add_item(menu, "Запретить на время").setSubmenu_(timed)
        self.display_item = self.add_item(menu, "Не гасить экран", "display:")

        menu.addItem_(NSMenuItem.separatorItem())
        self.block_item = self.add_item(menu, "Claude только через VPN", "block:")
        self.vpn_item = self.add_item(menu, "")  # серая строка: идёт ли Claude через VPN
        self.test_item = self.add_item(menu, "Проверить блокировку", "testBlock:")

        menu.addItem_(NSMenuItem.separatorItem())
        self.login_item = self.add_item(menu, "Запускать при входе", "login:")
        self.nopass_item = self.add_item(menu, "Не спрашивать пароль", "nopass:")
        menu.addItem_(NSMenuItem.separatorItem())
        self.add_item(menu, "Выход", "quit:", "q")
        self.item.setMenu_(menu)

    # Состояние и интерфейс

    @objc.python_method
    def refresh(self):
        if self.caff and self.caff.poll() is not None:  # caffeinate убили снаружи
            log.info("caffeinate exited with %s", self.caff.returncode)
            self.caff = None
            save_settings(keep_display_on=False)
        if self.block:
            route = claude_route()
            if route != self.route:
                log.info("claude route: %s -> %s", self.route, route)
                self.route = route
        state = sleep_disabled()
        if not state:
            self.until = None  # сон разрешили (в том числе из терминала): сессия на время закончилась
        if state != self.state:
            self.state = state
            self.item.button().setImage_(self.img_on if state else self.img_off)
        self.update_menu()

    @objc.python_method
    def update_menu(self):
        if self.busy:
            status = "Переключаю…"
        elif self.state and self.until:
            end = time.strftime("%H:%M", time.localtime(self.until))
            status = f"Сон запрещён до {end} (ещё {fmt_left(self.until - time.time())})"
        elif self.state:
            status = "Сон запрещён"
        else:
            status = "Сон разрешён"
        self.status_item.setTitle_(status)
        self.toggle_item.setTitle_("Разрешить сон" if self.state else "Запретить сон")
        self.display_item.setState_(1 if self.caff else 0)
        self.block_item.setState_(1 if self.block else 0)
        self.vpn_item.setHidden_(not self.block)
        self.test_item.setHidden_(not self.block)
        if self.route and self.route.startswith("utun"):
            self.vpn_item.setTitle_(f"Claude идёт через VPN ({self.route})")
        else:
            self.vpn_item.setTitle_("Нет VPN: Claude заблокирован")
        self.login_item.setState_(1 if login_item_enabled() else 0)
        self.nopass_item.setState_(1 if os.path.exists(SUDOERS_FILE) else 0)

    def menuNeedsUpdate_(self, _menu):
        if not self.busy:
            self.refresh()

    def tick_(self, _timer):
        if self.busy:
            return
        if self.state and self.until and time.time() >= self.until:
            self.until = None  # если диалог пароля отменят, не спрашиваем снова каждые 2 секунды
            self.apply(False)
            return
        self.refresh()

    # Переключение

    @objc.python_method
    def apply(self, on, until=None):
        if self.busy:
            return
        self.busy = True
        self.update_menu()

        def work():
            err = set_sleep_disabled(on)
            AppHelper.callAfter(self.applied, on, until, err)

        threading.Thread(target=work, daemon=True).start()

    @objc.python_method
    def applied(self, on, until, err):
        log.info("set disablesleep=%d -> %s", on, err or "ok")
        self.busy = False
        if err is None:
            self.until = until if on else None
        elif err != CANCELLED:
            self.alert("Не получилось переключить сон", err)
        self.refresh()

    def toggle_(self, _sender):
        self.apply(not self.state)

    def timed_(self, sender):
        until = time.time() + sender.tag()
        if self.state:
            self.until = until  # сон уже запрещён, просто ставим таймер
            self.update_menu()
        else:
            self.apply(True, until)

    # caffeinate

    @objc.python_method
    def set_display(self, on):
        if on and not self.caff:
            try:
                self.caff = start_caffeinate()
            except OSError as e:
                self.alert("Не получилось запустить caffeinate", str(e))
                return
        elif not on and self.caff:
            self.caff.terminate()
            self.caff.wait()
            self.caff = None
        log.info("keep display on: %s", on)
        save_settings(keep_display_on=on)

    def display_(self, _sender):
        self.set_display(not self.caff)
        self.update_menu()

    # Claude только через VPN

    @objc.python_method
    def set_block(self, on):
        err = block_claude_on() if on else block_claude_off()
        log.info("block claude=%s -> %s", on, err or "ok")
        if err is None:
            self.block = on
            self.route = claude_route() if on else None
            save_settings(block_claude=on, block_boot=boot_id() if on else None)
        elif err != CANCELLED:
            self.alert("Не получилось " + ("включить" if on else "выключить") + " блокировку", err)

    def block_(self, _sender):
        self.set_block(not self.block)
        self.update_menu()

    def testBlock_(self, _sender):
        if self.test_item.title() == "Проверяю…":
            return
        self.test_item.setTitle_("Проверяю…")

        def work():
            result = run_block_test()
            AppHelper.callAfter(self.test_done, *result)

        threading.Thread(target=work, daemon=True).start()

    @objc.python_method
    def test_done(self, title, message):
        self.test_item.setTitle_("Проверить блокировку")
        self.alert(title, message)

    # Настройки

    def login_(self, _sender):
        try:
            set_login_item(not login_item_enabled())
        except OSError as e:
            self.alert("Не получилось настроить автозапуск", str(e))
        self.update_menu()

    def nopass_(self, _sender):
        err = remove_sudoers() if os.path.exists(SUDOERS_FILE) else install_sudoers()
        if err and err != CANCELLED:
            self.alert("Не получилось", err)
        self.update_menu()

    def quit_(self, _sender):
        # Сессию на время заканчиваем, как Amphetamine. Бессрочный запрет оставляем как есть.
        if self.state and self.until and not self.busy:
            set_sleep_disabled(False)
        if self.caff:
            self.caff.terminate()  # галочку в настройках не трогаем: включится при следующем запуске
        NSApplication.sharedApplication().terminate_(None)

    @objc.python_method
    def alert(self, title, message):
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        a = NSAlert.alloc().init()
        a.setMessageText_(title)
        a.setInformativeText_(message)
        a.runModal()


def hold_single_instance_lock():
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(SUPPORT_DIR / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)  # уже запущен
    return lock


def main():
    _lock = hold_single_instance_lock()
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # без иконки в Dock
    delegate = SleepTool.alloc().init()
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()


if __name__ == "__main__":
    if "--write-agent" in sys.argv:  # для install.sh
        write_agent(run_at_load=True)
    else:
        main()
