"""What a computer needs before it can talk to the r1 over USB.

Windows: mtkclient reaches the r1 through libusb, which needs the WinUSB driver on every r1 USB
function (boot ROM 0E8D:0003, preloader 0E8D:2000, download agent 0E8D:2001). Windows puts its
serial port driver on the preloader and nothing on the other two, so the installer adds a WinUSB
driver package for each with libwdi (the library behind Zadig), whose command-line tool is
built into the Windows packages. UsbDk, used before, fails the preloader handshake on current
Windows 11.
Linux: a udev rule gives the logged-in user those three functions and keeps ModemManager off the
preloader's serial port. macOS needs nothing."""
import glob
import ntpath
import os
import subprocess
import sys
import time

from . import paths, r1

# mtkclient asks libusb for its UsbDk backend unless told otherwise; set before it is imported
BACKEND_ENV = 'MTK_USB_BACKEND'
if sys.platform == 'win32':
    os.environ.setdefault(BACKEND_ENV, 'winusb')
WDI = 'wdi-simple.exe'
RULE_NAME = '51-haretic-r1.rules'
# /run/host: the host's own folders, seen from a Flatpak sandbox
RULE_DIRS = ('/etc/udev/rules.d', '/usr/lib/udev/rules.d', '/lib/udev/rules.d',
             '/run/host/etc/udev/rules.d', '/run/host/usr/lib/udev/rules.d')
RULES = ''.join(
    f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{r1.VENDOR:04x}", ATTR{{idProduct}}=="{pid:04x}", '
    f'MODE="0666", TAG+="uaccess", ENV{{ID_MM_DEVICE_IGNORE}}="1"  # rabbit r1 {name}\n'
    for pid, name in r1.USB_IDS.items()) + \
    f'SUBSYSTEMS=="usb", ATTRS{{idVendor}}=="{r1.VENDOR:04x}", ENV{{ID_MM_DEVICE_IGNORE}}="1"\n'


def other_rule(path):
    """Whether a udev rules file already opens MediaTek's USB vendor ID to users, as mtkclient's own
    rules do."""
    try:
        with open(path, errors='replace') as f:
            lines = [line.lower() for line in f if not line.lstrip().startswith('#')]
    except OSError:
        return False
    return any(f'"{r1.VENDOR:04x}"' in line and ('uaccess' in line or 'mode="0666"' in line)
               for line in lines)


def needed():
    """None if USB is ready, else 'winusb' or 'udev'."""
    if sys.platform == 'win32':
        if os.environ.get(BACKEND_ENV, '').lower() == 'usbdk':  # the user's own UsbDk set-up
            return None
        return None if winusb_ready(bound_services(), store_listing()) else 'winusb'
    if sys.platform.startswith('linux'):
        if os.geteuid() == 0 or any(os.path.exists(os.path.join(d, RULE_NAME)) for d in RULE_DIRS) \
                or any(other_rule(p) for d in RULE_DIRS for p in glob.glob(os.path.join(d, '*.rules'))):
            return None
        return 'udev'
    return None


def inf_name(pid):
    return f'haretic_r1_{pid:04x}.inf'


def hardware_id(pid):
    return f'VID_{r1.VENDOR:04X}&PID_{pid:04X}'


def bound_services():
    """{pid: {device instance: driver service}} of every r1 function Windows has seen."""
    import winreg
    seen = {}
    for pid in r1.USB_IDS:
        nodes = seen[pid] = {}
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                 r'SYSTEM\CurrentControlSet\Enum\USB' + '\\' + hardware_id(pid))
        except OSError:
            continue
        with key:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(key, name) as node:
                        nodes[name] = str(winreg.QueryValueEx(node, 'Service')[0])
                except OSError:
                    nodes[name] = ''
    return seen


def store_listing():
    """Windows' list of added driver packages; the labels follow its language, the names don't."""
    try:
        return subprocess.run(['pnputil', '/enum-drivers'], capture_output=True, text=True, errors='replace',
                              timeout=60, creationflags=0x08000000).stdout  # CREATE_NO_WINDOW
    except (OSError, subprocess.SubprocessError):
        return ''


def stale(services):
    """The device instances Windows keeps with another driver than WinUSB, as (pid, instance)."""
    return [(pid, inst) for pid, nodes in services.items() for inst, service in nodes.items()
            if service.lower() != 'winusb']


def winusb_ready(services, listing):
    """Whether every r1 function will come up with WinUSB: no instance remembered with another
    driver, and each either seen with WinUSB or covered by the installer's driver package."""
    listing = listing.lower()
    return not stale(services) and all(
        services.get(pid) or inf_name(pid) in listing for pid in r1.USB_IDS)


def winusb_script(tool, folder, services):
    """The batch file run as administrator: forget the instances bound to another driver, so
    Windows chooses again when the r1 is next plugged in, then add a WinUSB package per function
    (libwdi installs on a plugged r1 directly and otherwise into the driver store)."""
    lines = ['@echo off']
    for pid, inst in stale(services):
        lines.append(f'pnputil /remove-device "USB\\{hardware_id(pid)}\\{inst}"')
    for pid, name in r1.USB_IDS.items():
        dest = ntpath.join(folder, f'{pid:04x}')
        lines += [f'"{tool}" --vid 0x{r1.VENDOR:04X} --pid 0x{pid:04X} --type 0 --name "rabbit r1 {name}" '
                  f'--manufacturer "rabbit" --inf {inf_name(pid)} --dest "{dest}" --timeout 120000',
                  'if not %errorlevel%==0 exit /b %errorlevel%']  # libwdi's errors are negative
    return '\r\n'.join(lines + ['exit /b 0', ''])


def wdi_tool():
    """libwdi's installer, bundled with the Windows packages."""
    path = next((p for p in (paths.resource(WDI), paths.resource('build', WDI)) if os.path.exists(p)), None)
    if not path:
        raise RuntimeError('This copy of the installer has no USB driver tool. Use the Windows setup or '
                           'portable download, or give the r1 the WinUSB driver with Zadig '
                           '(zadig.akeo.ie) for ' +
                           ', '.join(f'{r1.VENDOR:04X}:{pid:04X}' for pid in r1.USB_IDS) + '.')
    return path


def install_winusb(folder):
    """Add the WinUSB driver packages as administrator (Windows asks for permission once) and wait."""
    import ctypes
    from ctypes import wintypes

    tool = wdi_tool()
    os.makedirs(folder, exist_ok=True)
    script, log = os.path.join(folder, 'winusb.cmd'), os.path.join(folder, 'winusb.log')
    with open(script, 'w', newline='') as f:
        f.write(winusb_script(tool, folder, bound_services()))

    class Info(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('fMask', ctypes.c_ulong), ('hwnd', wintypes.HWND),
                    ('lpVerb', wintypes.LPCWSTR), ('lpFile', wintypes.LPCWSTR),
                    ('lpParameters', wintypes.LPCWSTR), ('lpDirectory', wintypes.LPCWSTR),
                    ('nShow', ctypes.c_int), ('hInstApp', wintypes.HINSTANCE), ('lpIDList', ctypes.c_void_p),
                    ('lpClass', wintypes.LPCWSTR), ('hkeyClass', wintypes.HKEY), ('dwHotKey', wintypes.DWORD),
                    ('hIcon', wintypes.HANDLE), ('hProcess', wintypes.HANDLE)]
    info = Info()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x40  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = 'runas'
    info.lpFile = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'cmd.exe')
    info.lpParameters = f'/d /c ""{script}" > "{log}" 2>&1"'
    info.nShow = 0  # no console window
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        raise RuntimeError('Windows did not start the driver installer (permission refused?).')
    ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 900000)
    code = wintypes.DWORD()
    ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
    ctypes.windll.kernel32.CloseHandle(info.hProcess)
    try:
        with open(log, errors='replace') as f:
            said = f.read().strip()
    except OSError:
        said = ''
    if code.value or not winusb_ready(bound_services(), store_listing()):
        last = said.splitlines()[-1].strip() if said else ''
        raise RuntimeError(f'The USB driver was not installed (code {code.value})' +
                           (f': {last}' if last else '.'))
    return said


def install_udev():
    """Install the udev rule with pkexec (asks for the password); outside a Flatpak sandbox
    through flatpak-spawn."""
    script = (f'printf %s "$1" > /etc/udev/rules.d/{RULE_NAME} && udevadm control --reload-rules '
              '&& udevadm trigger --subsystem-match=usb')
    cmd = ['pkexec', 'sh', '-c', script, 'sh', RULES]
    if os.path.exists('/.flatpak-info'):
        cmd = ['flatpak-spawn', '--host'] + cmd
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if r.returncode:
        raise RuntimeError('USB access was not set up' + (f': {r.stderr.strip()}' if r.stderr.strip() else
                                                          ' (the password prompt was closed).'))
    time.sleep(1)
