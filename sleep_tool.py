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
import select
import shlex
import socket
import struct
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
    NSWorkspace,
    NSWorkspaceDidWakeNotification,
)
from CoreFoundation import CFRunLoopAddSource, CFRunLoopGetMain, kCFRunLoopCommonModes
from Foundation import NSDate, NSObject, NSRunLoop, NSRunLoopCommonModes, NSTimer
from PyObjCTools import AppHelper
from SystemConfiguration import (
    SCDynamicStoreCopyValue,
    SCDynamicStoreCreate,
    SCDynamicStoreCreateRunLoopSource,
    SCDynamicStoreSetNotificationKeys,
)

HERE = Path(__file__).resolve().parent
ICON_ON = str(HERE / "icons" / "on.pdf")
ICON_OFF = str(HERE / "icons" / "off.pdf")

PMSET = "/usr/bin/pmset"
CAFFEINATE = "/usr/bin/caffeinate"
PFCTL = "/sbin/pfctl"
ROUTE = "/sbin/route"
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

# pmset пишет флаг сюда (SystemPowerSettings → SleepDisabled), каждый раз заменяя файл
PM_PREFS = "/Library/Preferences/com.apple.PowerManagement.plist"
NET_SETTLE = 0.3  # секунды: пачку событий (сеть, файл питания) обрабатываем один раз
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
    # Быстрый путь: флаг лежит в файле настроек питания, читаем его без запуска pmset.
    try:
        v = plistlib.loads(Path(PM_PREFS).read_bytes()).get("SystemPowerSettings", {}).get("SleepDisabled")
        if isinstance(v, bool):
            return v
    except (OSError, plistlib.InvalidFileException, AttributeError):
        pass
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
# Правило файрвола пускает к адресам Claude только через VPN. Режимов два:
#   «любой VPN»: через любой utun*, а через Wi-Fi и кабель нельзя;
#   конкретный VPN (например, Happ): только пакеты с адресом его туннеля,
#   так что ни Wi-Fi, ни второй VPN (AWG) Claude не увидят.
# Правило живёт в ядре и держится, даже если Sleep Tool закрыт.
# После перезагрузки его заново ставит приложение.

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


def pf_rules_text(addr=None):
    """addr: адрес туннеля выбранного VPN; None значит «любой VPN»."""
    src = f" inet from {addr}" if addr else ""
    return (
        "# Sleep Tool: Claude только через " + (f"VPN с адресом {addr}" if addr else "любой VPN") + "\n"
        f"table <claude> const {{ {', '.join(claude_addresses())} }}\n"
        f"pass out quick on {{ {TUNNELS} }}{src} to <claude>\n"
        "block return out quick to <claude>\n"
    )


def route_cmds(addr):
    """Маршрут к Claude через туннель выбранного VPN, чтобы его не перехватил второй VPN."""
    add = [[ROUTE, "-n", "add", "-net", n, "-interface", addr] for n in CLAUDE_NETS if ":" not in n]
    delete = [[ROUTE, "-n", "delete", "-net", n] for n in CLAUDE_NETS if ":" not in n]
    return add, delete


def pf_load_quiet():
    """Грузит уже лежащий файл правил без пароля. True, если вышло."""
    if not (os.path.exists(PF_RULES) and os.path.exists(SUDOERS_FILE)):
        return False
    if subprocess.run(["/usr/bin/sudo", "-n", PFCTL, "-a", PF_ANCHOR, "-f", PF_RULES],
                      capture_output=True).returncode != 0:
        return False
    subprocess.run(["/usr/bin/sudo", "-n", PFCTL, "-E"], capture_output=True)  # pf мог быть выключен
    return True


def block_claude_on(addr=None, reload_only=False):
    text = pf_rules_text(addr)
    try:
        same = Path(PF_RULES).read_text() == text
    except OSError:
        same = False
    if (same or reload_only) and pf_load_quiet():
        return None
    # С паролем: заново кладём правила в файл root (без пароля его не подменить),
    # обновляем правило sudoers, если оно есть, включаем pf и грузим правила.
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write(text)
    try:
        cmd = (f"/bin/mkdir -p {os.path.dirname(PF_RULES)} && /usr/bin/install -m 0644 "
               f"-o root -g wheel {shlex.quote(f.name)} {PF_RULES} && ")
        if os.path.exists(SUDOERS_FILE):
            cmd += sudoers_install_cmd(addr) + " && "
        cmd += (f"{{ {PFCTL} -E 2>/dev/null; true; }} && "
                + shlex.join([PFCTL, "-a", PF_ANCHOR, "-f", PF_RULES]))
        return run_as_admin(cmd, "Sleep Tool хочет пускать Claude только через VPN.")
    finally:
        os.unlink(f.name)


def block_claude_off(addr=None):
    err = run_root([[PFCTL, "-a", PF_ANCHOR, "-F", "all"]],
                   "Sleep Tool хочет выключить блокировку Claude без VPN.")
    if err is None and addr:
        for c in route_cmds(addr)[1]:  # прибитый маршрут больше не нужен
            subprocess.run(["/usr/bin/sudo", "-n", *c], capture_output=True)
    return err


def pin_route(addr):
    """Без пароля ставит маршрут к Claude через туннель addr. True, если вышло."""
    if not os.path.exists(SUDOERS_FILE):
        return False
    add, delete = route_cmds(addr)
    ok = True
    for d, a in zip(delete, add):
        subprocess.run(["/usr/bin/sudo", "-n", *d], capture_output=True)  # старый маршрут, если был
        ok &= subprocess.run(["/usr/bin/sudo", "-n", *a], capture_output=True).returncode == 0
    return ok


def boot_id():
    return subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"],
                          capture_output=True, text=True).stdout.split(",")[0]


def claude_route():
    """Через какой интерфейс сейчас пошёл бы трафик к Claude."""
    out = subprocess.run([ROUTE, "-n", "get", PROBE_IP], capture_output=True, text=True).stdout
    m = re.search(r"interface:\s*(\S+)", out)
    return m.group(1) if m else None


def vpn_services():
    """VPN из настроек macOS: [(id, имя, подключён ли)]."""
    out = subprocess.run(["/usr/sbin/scutil", "--nc", "list"], capture_output=True, text=True).stdout
    found = re.findall(r'^\*?\s*\(([^)]*)\)\s+([0-9A-F-]{36})\s+VPN \([^)]*\)\s+"([^"]*)"', out, re.M)
    return [(sid, name, status == "Connected") for status, sid, name in found]


def vpn_tunnel(sid):
    """(интерфейс, адрес) туннеля подключённого VPN или None. Читает SCDynamicStore:
    ключ State:/Network/Service/<id>/IPv4 есть, только пока VPN подключён."""
    store = SCDynamicStoreCreate(None, "sleep-tool", None, None)
    v = SCDynamicStoreCopyValue(store, f"State:/Network/Service/{sid}/IPv4")
    if not v or not v.get("InterfaceName") or not v.get("Addresses"):
        return None
    return str(v["InterfaceName"]), str(v["Addresses"][0])


def tunnel_interfaces():
    """utun* с IPv4-адресом: {интерфейс: адрес}."""
    out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True).stdout
    found = {}
    for block in re.split(r"\n(?=\S)", out):
        m = re.match(r"(utun\d+):", block)
        a = re.search(r"\binet (\S+)", block)
        if m and a:
            found[m.group(1)] = a.group(1)
    return found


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


def run_block_test(mode):
    """mode: {"mode": "any"} или {"mode": "vpn", "id", "name", "addr"}."""
    want = mode.get("name") if mode.get("mode") == "vpn" else None
    tunnel = vpn_tunnel(mode["id"]) if want else None
    lines, ok = [], True

    def line(good, text):
        nonlocal ok
        ok &= good
        lines.append(("✅ " if good else "❌ ") + text)

    iface = physical_interface()
    if iface:
        r = probe(iface)
        line(r != "open", f"Напрямую через {iface}: " + ("Claude доступен, блокировка не работает"
                                                         if r == "open" else "заблокировано"))
    for tun, addr in sorted(tunnel_interfaces().items()):
        mine = tunnel and tun == tunnel[0]
        r = probe(tun)
        if want and not mine:
            line(r != "open", f"Через другой VPN ({tun}, {addr}): "
                 + ("Claude доступен, а не должен" if r == "open" else "заблокировано"))
        elif r == "open" or not want:
            lines.append(f"{'✅' if r == 'open' else 'ℹ️'} Через {want or 'VPN'} ({tun}): "
                         + ("Claude доступен" if r == "open" else f"не открылось ({r})"))
        else:
            line(False, f"Через {want} ({tun}): не открылось ({r})")
    if want and not tunnel:
        lines.append(f"ℹ️ {want} не подключён, поэтому Claude сейчас недоступен совсем.")
    route = claude_route()
    lines.append(f"Сейчас Claude идёт через {route or '?'}.")
    log.info("block test (%s): %s", want or "any", " | ".join(lines))
    return ("Блокировка работает" if ok else "Блокировка не сработала"), "\n\n".join(lines)


# --- события системы вместо опроса --------------------------------------

def watch_file(path, callback):
    """Фоновый поток: callback(), когда файл path изменился. kqueue следит за папкой
    (файл заменяют целиком, через переименование) и за самим файлом."""
    def sig():
        try:
            st = os.stat(path)
            return st.st_ino, st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def run():
        kq = select.kqueue()
        evtonly = getattr(os, "O_EVTONLY", 0x8000)
        dfd = os.open(os.path.dirname(path), evtonly)
        kq.control([select.kevent(dfd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                                  select.KQ_NOTE_WRITE)], 0)
        ffd, last = None, None
        while True:
            now = sig()
            if now and (last is None or now[0] != last[0]):  # новый файл: следим за ним
                if ffd is not None:
                    os.close(ffd)
                try:
                    ffd = os.open(path, evtonly)
                    kq.control([select.kevent(
                        ffd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB
                        | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)], 0)
                except OSError:
                    ffd = None
            if last is not None and now != last:
                callback()
            last = now
            kq.control(None, 8)  # спим, пока ядро не сообщит об изменении

    threading.Thread(target=run, daemon=True, name=f"watch {path}").start()


RTM_ADD, RTM_DELETE, RTM_CHANGE, RTM_NEWADDR, RTM_DELADDR = 1, 2, 3, 0xC, 0xD
RTF_LLINFO, RTF_WASCLONED = 0x400, 0x20000


def watch_routes(callback):
    """Фоновый поток: callback(), когда в таблице маршрутов что-то добавили, убрали
    или поменяли адрес интерфейса. Клоны маршрутов и ARP пропускаем: это шум."""
    def run():
        s = socket.socket(socket.AF_ROUTE, socket.SOCK_RAW, 0)
        while True:
            m = s.recv(8192)
            if len(m) < 12:
                continue
            kind = m[3]
            if kind in (RTM_ADD, RTM_DELETE, RTM_CHANGE):
                if struct.unpack_from("i", m, 8)[0] & (RTF_LLINFO | RTF_WASCLONED):
                    continue
            elif kind not in (RTM_NEWADDR, RTM_DELADDR):
                continue
            callback()

    threading.Thread(target=run, daemon=True, name="watch routes").start()


# --- правило sudoers (чтобы не спрашивать пароль) -----------------------

def root_commands(addr=None):
    cmds = [
        f"{PMSET} -a disablesleep 0", f"{PMSET} -a disablesleep 1",
        f"{PFCTL} -E", f"{PFCTL} -a {PF_ANCHOR} -f {PF_RULES}", f"{PFCTL} -a {PF_ANCHOR} -F all",
    ]
    if addr:
        add, delete = route_cmds(addr)
        cmds += [" ".join(c) for c in add + delete]
    return cmds


def current_vpn_addr():
    mode = load_settings().get("block") or {}
    return mode.get("addr")


def sudoers_install_cmd(addr="current"):
    if addr == "current":
        addr = current_vpn_addr()
    user = getpass.getuser()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
        raise ValueError(f"Странное имя пользователя: {user!r}")
    if addr and not re.fullmatch(r"[0-9.]+", addr):
        raise ValueError(f"Странный адрес VPN: {addr!r}")
    rule = f"{user} ALL=(root) NOPASSWD: " + ", ".join(root_commands(addr))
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
        settings = load_settings()
        # Режим блокировки: None, {"mode": "any"} или {"mode": "vpn", "id", "name", "addr"}
        self.block = settings.get("block") or ({"mode": "any"} if settings.get("block_claude") else None)
        self.route = None   # интерфейс, через который сейчас идёт трафик к Claude
        self.tunnel = None  # (интерфейс, адрес) выбранного VPN, если он подключён
        self.pinned = None  # интерфейс, к которому прибит маршрут до Claude
        self.net_pending = False
        self.power_pending = False
        self.expiry = None  # NSTimer на конец сессии «на время»
        self.img_on = load_icon(ICON_ON)
        self.img_off = load_icon(ICON_OFF)

        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.item.setAutosaveName_("SleepTool")
        self.item.button().setToolTip_("Sleep Tool")
        self.build_menu()
        if load_settings().get("keep_display_on"):
            self.set_display(True)  # галочка переживает перезапуск
        if self.block and settings.get("block_boot") != boot_id():
            self.set_block(self.block, reboot=True)  # после перезагрузки правило надо поставить заново
        if self.block:
            self.watch_vpn()
        self.refresh()

        # Опроса нет: система сама сообщает об изменениях.
        watch_file(PM_PREFS, lambda: AppHelper.callAfter(self.power_changed))  # pmset, в том числе из терминала
        watch_routes(lambda: AppHelper.callAfter(self.network_changed))       # маршруты и адреса
        self.sc_store = SCDynamicStoreCreate(None, "sleep-tool", self.sc_changed, None)
        SCDynamicStoreSetNotificationKeys(self.sc_store, ["State:/Network/Global/IPv4"],
                                          ["State:/Network/Service/.*/IPv4"])  # VPN подключился и отключился
        CFRunLoopAddSource(CFRunLoopGetMain(),
                           SCDynamicStoreCreateRunLoopSource(None, self.sc_store, 0), kCFRunLoopCommonModes)
        NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
            self, "didWake:", NSWorkspaceDidWakeNotification, None)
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
        self.block_menu = NSMenu.alloc().init()
        self.block_menu.setDelegate_(self)  # список VPN обновляется при каждом открытии
        self.block_item = self.add_item(menu, "Claude только через VPN")
        self.block_item.setSubmenu_(self.block_menu)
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
        state = sleep_disabled()
        if not state and self.until:
            self.until = None  # сон разрешили (в том числе из терминала): сессия на время закончилась
            self.schedule_expiry()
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
        b = self.block or {}
        self.block_item.setTitle_("Claude только через " + (
            b["name"] if b.get("mode") == "vpn" else "VPN"))
        self.block_item.setState_(1 if b else 0)
        self.vpn_item.setHidden_(not b)
        self.test_item.setHidden_(not b)
        self.vpn_item.setTitle_(self.vpn_status())
        self.login_item.setState_(1 if login_item_enabled() else 0)
        self.nopass_item.setState_(1 if os.path.exists(SUDOERS_FILE) else 0)

    def menuNeedsUpdate_(self, menu):
        if menu is self.block_menu:
            self.fill_block_menu()
        elif not self.busy:
            self.refresh()

    # События системы

    @objc.python_method
    def power_changed(self):
        # Замена файла даёт несколько событий подряд: смотрим один раз, когда успокоится.
        if not self.power_pending:
            self.power_pending = True
            AppHelper.callLater(NET_SETTLE, self.power_settled)

    @objc.python_method
    def power_settled(self):
        self.power_pending = False
        if not self.busy:
            self.refresh()

    @objc.python_method
    def sc_changed(self, _store, _keys, _info):
        self.network_changed()

    @objc.python_method
    def network_changed(self):
        # Сеть шлёт события пачками: ждём, пока успокоится, и смотрим один раз.
        if self.block and not self.net_pending:
            self.net_pending = True
            AppHelper.callLater(NET_SETTLE, self.network_settled)

    @objc.python_method
    def network_settled(self):
        self.net_pending = False
        if self.block:
            self.watch_vpn()
            self.update_menu()

    def didWake_(self, _note):
        self.expire_if_due()
        self.refresh()
        self.network_changed()

    @objc.python_method
    def schedule_expiry(self):
        if self.expiry:
            self.expiry.invalidate()
            self.expiry = None
        if self.state and self.until:
            self.expiry = NSTimer.alloc().initWithFireDate_interval_target_selector_userInfo_repeats_(
                NSDate.dateWithTimeIntervalSince1970_(self.until), 0, self, "expire:", None, False)
            NSRunLoop.currentRunLoop().addTimer_forMode_(self.expiry, NSRunLoopCommonModes)

    def expire_(self, _timer):
        self.expiry = None
        self.expire_if_due()

    @objc.python_method
    def expire_if_due(self):
        if self.busy or not (self.state and self.until):
            return
        if time.time() >= self.until - 1:
            self.until = None  # если диалог пароля отменят, не спрашиваем снова
            self.apply(False)
        else:
            self.schedule_expiry()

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
        self.schedule_expiry()

    def toggle_(self, _sender):
        self.apply(not self.state)

    def timed_(self, sender):
        until = time.time() + sender.tag()
        if self.state:
            self.until = until  # сон уже запрещён, просто ставим таймер
            self.schedule_expiry()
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
            proc = self.caff
            threading.Thread(target=lambda: (proc.wait(), AppHelper.callAfter(self.caff_exited, proc)),
                             daemon=True).start()
        elif not on and self.caff:
            proc, self.caff = self.caff, None
            proc.terminate()
        log.info("keep display on: %s", on)
        save_settings(keep_display_on=on)

    @objc.python_method
    def caff_exited(self, proc):
        if proc is not self.caff:
            return  # это мы его выключили
        log.info("caffeinate exited with %s", proc.returncode)  # убили снаружи
        self.caff = None
        save_settings(keep_display_on=False)
        self.update_menu()

    def display_(self, _sender):
        self.set_display(not self.caff)
        self.update_menu()

    # Claude только через VPN

    @objc.python_method
    def watch_vpn(self):
        b = self.block
        tunnel = vpn_tunnel(b["id"]) if b.get("mode") == "vpn" else None
        if tunnel != self.tunnel and b.get("mode") == "vpn":
            log.info("%s: %s", b["name"], f"подключён, {tunnel[0]} {tunnel[1]}" if tunnel
                     else "отключился, Claude заблокирован")
        self.tunnel = tunnel
        route = claude_route()
        if self.tunnel and self.tunnel[1] == b["addr"] and route != self.tunnel[0] \
                and self.pinned != self.tunnel[0]:
            # Claude пошёл мимо выбранного VPN (например, через AWG): прибиваем маршрут к нему.
            self.pinned = self.tunnel[0]
            log.info("pin claude route to %s (%s): %s", *self.tunnel, pin_route(b["addr"]))
            route = claude_route()
        if not self.tunnel:
            self.pinned = None  # VPN отключился: при следующем подключении прибьём снова
        if route != self.route:
            log.info("claude route: %s -> %s", self.route, route)
            self.route = route

    @objc.python_method
    def vpn_status(self):
        b = self.block or {}
        if b.get("mode") != "vpn":
            if self.route and self.route.startswith("utun"):
                return f"Claude идёт через VPN ({self.route})"
            return "Нет VPN: Claude заблокирован"
        name = b["name"]
        if not self.tunnel:
            return f"{name} не подключён: Claude заблокирован"
        if self.tunnel[1] != b["addr"]:
            return f"У {name} сменился адрес: выбери его заново"
        if self.route == self.tunnel[0]:
            return f"Claude идёт через {name} ({self.route})"
        return f"Claude идёт мимо {name} ({self.route}): заблокирован"

    @objc.python_method
    def fill_block_menu(self):
        m = self.block_menu
        m.removeAllItems()
        b = self.block or {}
        off = self.add_item(m, "Не блокировать", "chooseBlock:")
        off.setRepresentedObject_("off")
        off.setState_(0 if b else 1)
        anyv = self.add_item(m, "Любой VPN", "chooseBlock:")
        anyv.setRepresentedObject_("any")
        anyv.setState_(1 if b.get("mode") == "any" else 0)
        m.addItem_(NSMenuItem.separatorItem())
        for sid, name, connected in vpn_services():
            it = self.add_item(m, name if connected else f"{name} (не подключён)", "chooseBlock:")
            it.setRepresentedObject_(sid)
            it.setState_(1 if b.get("id") == sid else 0)

    def chooseBlock_(self, sender):
        choice = sender.representedObject()
        if choice == "off":
            mode = None
        elif choice == "any":
            mode = {"mode": "any"}
        else:
            name = next((n for sid, n, _ in vpn_services() if sid == choice), choice)
            tunnel = vpn_tunnel(choice)
            if not tunnel:
                self.alert(f"{name} не подключён",
                           f"Подключи {name} и выбери его снова: Sleep Tool запомнит адрес его туннеля.")
                return
            mode = {"mode": "vpn", "id": choice, "name": name, "addr": tunnel[1]}
        self.set_block(mode)
        self.update_menu()

    @objc.python_method
    def set_block(self, mode, reboot=False):
        old = self.block if not reboot else None
        if mode:
            err = block_claude_on(mode.get("addr"), reload_only=reboot)
        else:
            err = block_claude_off((old or {}).get("addr"))
        log.info("block claude=%s -> %s", mode, err or "ok")
        if err is None:
            if old and old.get("addr") and old.get("addr") != (mode or {}).get("addr"):
                for c in route_cmds(old["addr"])[1]:
                    subprocess.run(["/usr/bin/sudo", "-n", *c], capture_output=True)
            self.block = mode
            self.pinned = None
            save_settings(block=mode, block_claude=None, block_boot=boot_id() if mode else None)
            if mode:
                self.watch_vpn()
        elif err != CANCELLED:
            self.alert("Не получилось " + ("включить" if mode else "выключить") + " блокировку", err)

    def testBlock_(self, _sender):
        if self.test_item.title() == "Проверяю…":
            return
        self.test_item.setTitle_("Проверяю…")

        def work():
            result = run_block_test(self.block or {})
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
