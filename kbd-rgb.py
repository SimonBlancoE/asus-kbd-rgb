#!/usr/bin/env python3
"""
asus-kbd-rgb — Control RGB keyboard backlight on ASUS laptops (Linux).

Uses the standard HID LampArray protocol (Usage Page 0x59) via hidraw.
Works with ASUS Vivobook S14 and potentially other ASUS laptops with
I2C-HID keyboard controllers. No kernel modules or Secure Boot issues.

Usage:
    kbd-rgb set RED GREEN BLUE     Set color using RGB values (0-255)
    kbd-rgb set #RRGGBB            Set color using hex code
    kbd-rgb set COLOR_NAME         Set a named color (red, green, blue, ...)
    kbd-rgb off                    Turn off the backlight
    kbd-rgb reset                  Restore device default (autonomous mode)
    kbd-rgb info                   Show device and lamp information
    kbd-rgb save [NAME]            Save current color as default (or named preset)
    kbd-rgb restore [NAME]         Restore saved color (default or named preset)
    kbd-rgb presets                List saved presets
    kbd-rgb install                Install binary + udev rule system-wide
    kbd-rgb uninstall              Remove installed files
    kbd-rgb setup                  Deprecated alias for 'install'
"""

import argparse
import fcntl
import shutil
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# ── HID constants ──────────────────────────────────────────────────────────────

HIDIOCGFEATURE = 0xC0114807  # ioctl: get feature report
HIDIOCSFEATURE = 0xC0114806  # ioctl: set feature report

REPORT_LAMP_ATTRIBUTES = 0x41
REPORT_LAMP_RANGE_UPDATE = 0x45
REPORT_LAMP_CONTROL = 0x46

# Known ASUS VID:PID pairs with HID LampArray keyboards.
# Add new entries here to support more models.
KNOWN_DEVICES = [
    ("0B05", "5570"),  # ASUS Vivobook S14 (ITE5570)
]

# ── Named colors ───────────────────────────────────────────────────────────────

COLORS = {
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "white": (255, 255, 255),
    "cyan": (0, 255, 255),
    "magenta": (255, 0, 255),
    "yellow": (255, 255, 0),
    "orange": (255, 128, 0),
    "purple": (128, 0, 255),
    "pink": (255, 64, 128),
    "teal": (0, 128, 128),
    "warm": (255, 180, 100),
    "cool": (100, 160, 255),
}

# ── Config ─────────────────────────────────────────────────────────────────────

_xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
CONFIG_DIR = Path(_xdg if _xdg else Path.home() / ".config") / "asus-kbd-rgb"
CONFIG_FILE = CONFIG_DIR / "config.json"

INSTALL_PATH = Path("/usr/local/bin/kbd-rgb")
LEGACY_INSTALL_PATH = Path("/usr/bin/kbd-rgb")
RULE_PATH = Path("/etc/udev/rules.d/90-asus-kbd-rgb.rules")
SERVICE_PATH = Path("/etc/systemd/system/asus-kbd-rgb-restore.service")
SLEEP_HOOK_PATH = Path("/usr/lib/systemd/system-sleep/asus-kbd-rgb")

SERVICE_CONTENT = """[Unit]
Description=Restore ASUS keyboard RGB color on boot
After=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c '/usr/bin/sleep 1; /usr/local/bin/kbd-rgb restore'

[Install]
WantedBy=multi-user.target
"""

SLEEP_HOOK_CONTENT = """#!/bin/sh
set -eu

case "${1:-}" in
  post)
    /usr/bin/sleep 1
    /usr/local/bin/kbd-rgb restore || true
    ;;
esac
"""


def load_config():
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        return {}
    except (json.JSONDecodeError, ValueError, OSError):
        return {}


def save_config(cfg):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Atomic write: write to temp file, then rename
    fd, tmp_path = tempfile.mkstemp(dir=str(CONFIG_DIR), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, str(CONFIG_FILE))
        os.chmod(str(CONFIG_FILE), 0o600)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ── Device detection ───────────────────────────────────────────────────────────

_HIDRAW_RE = re.compile(r"^hidraw\d+$")


def find_hidraw():
    """Auto-detect the hidraw device by scanning sysfs for known VID:PID pairs."""
    hid_bus = Path("/sys/bus/hid/devices")
    if not hid_bus.exists():
        return None

    for entry in hid_bus.iterdir():
        uevent_path = entry / "uevent"
        if not uevent_path.exists():
            continue

        try:
            uevent = uevent_path.read_text()
        except OSError:
            continue

        hid_id = ""
        for line in uevent.splitlines():
            if line.startswith("HID_ID="):
                hid_id = line.split("=", 1)[1]
                break

        if not hid_id:
            continue

        # HID_ID format: BBBB:VVVVVVVV:PPPPPPPP (bus:vendor:product)
        parts = hid_id.split(":")
        if len(parts) != 3:
            continue

        vid = parts[1].lstrip("0").upper() or "0"
        pid = parts[2].lstrip("0").upper() or "0"

        for known_vid, known_pid in KNOWN_DEVICES:
            if vid == known_vid.lstrip("0").upper() and pid == known_pid.lstrip("0").upper():
                hidraw_dir = entry / "hidraw"
                if not hidraw_dir.exists():
                    continue
                for hidraw_entry in hidraw_dir.iterdir():
                    name = hidraw_entry.name
                    if not _HIDRAW_RE.match(name):
                        continue
                    dev_path = Path("/dev") / name
                    if dev_path.exists():
                        return str(dev_path)
    return None


def require_device():
    """Find the device or exit with a helpful error."""
    dev = find_hidraw()
    if not dev:
        print("Error: No compatible ASUS keyboard found.", file=sys.stderr)
        print("", file=sys.stderr)
        print("Supported devices:", file=sys.stderr)
        for vid, pid in KNOWN_DEVICES:
            print(f"  VID:PID = {vid}:{pid}", file=sys.stderr)
        print("", file=sys.stderr)
        print("Make sure the keyboard is connected and the HID driver is loaded.", file=sys.stderr)
        sys.exit(1)
    return dev


# ── HID communication ─────────────────────────────────────────────────────────

def _self_path():
    """Resolve the full path to this script (for use in sudo hints)."""
    return str(Path(sys.argv[0]).resolve())


def _service_installed():
    return SERVICE_PATH.exists()


def _permission_error(dev_path):
    self_path = _self_path()
    print(f"Error: Permission denied accessing {dev_path}", file=sys.stderr)
    print("", file=sys.stderr)
    print("Fix options:", file=sys.stderr)
    print(f"  1. Run with sudo:  sudo {self_path} ...", file=sys.stderr)
    print(f"  2. Install udev rule:  sudo {self_path} install", file=sys.stderr)
    print("     Then log out and back in (or reboot).", file=sys.stderr)
    if _service_installed():
        print("", file=sys.stderr)
        print("Note: the restore service only runs saved colors on boot/resume as root.", file=sys.stderr)
        print("It does not grant your user direct access to hidraw devices.", file=sys.stderr)
    sys.exit(1)


def hid_set_feature(dev_path, report):
    """Send a HID Set Feature Report via ioctl."""
    try:
        fd = os.open(dev_path, os.O_RDWR)
    except PermissionError:
        _permission_error(dev_path)
    except OSError as e:
        print(f"Error: Cannot open {dev_path}: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        buf = bytearray(report)
        fcntl.ioctl(fd, HIDIOCSFEATURE, buf)
    except PermissionError:
        _permission_error(dev_path)
    except OSError as e:
        print(f"Error: ioctl failed on {dev_path}: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        os.close(fd)


def hid_get_feature(dev_path, report_id, size=64):
    """Read a HID Get Feature Report via ioctl."""
    try:
        fd = os.open(dev_path, os.O_RDWR)
    except PermissionError:
        _permission_error(dev_path)
    except OSError as e:
        print(f"Error: Cannot open {dev_path}: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        buf = bytearray(size)
        buf[0] = report_id
        fcntl.ioctl(fd, HIDIOCGFEATURE, buf)
        return bytes(buf)
    except PermissionError:
        _permission_error(dev_path)
    except OSError as e:
        print(f"Error: ioctl failed on {dev_path}: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        os.close(fd)


# ── Commands ───────────────────────────────────────────────────────────────────

def cmd_set(dev, r, g, b, intensity=255, quiet=False):
    """Set keyboard color: disable autonomous mode, then send color."""
    # Disable autonomous mode
    hid_set_feature(dev, bytes([REPORT_LAMP_CONTROL, 0x00]))
    # Send LampRangeUpdateReport
    report = struct.pack("<BBHHBBBB", REPORT_LAMP_RANGE_UPDATE,
                         0x01, 0x0000, 0x0000, r, g, b, intensity)
    hid_set_feature(dev, report)
    # Track last color for 'save' command
    cfg = load_config()
    cfg["last_color"] = {"r": r, "g": g, "b": b, "intensity": intensity}
    save_config(cfg)
    if not quiet:
        print(f"Color set: rgb({r}, {g}, {b}) intensity={intensity}")


def cmd_off(dev):
    """Turn off the backlight by setting color to black."""
    hid_set_feature(dev, bytes([REPORT_LAMP_CONTROL, 0x00]))
    report = struct.pack("<BBHHBBBB", REPORT_LAMP_RANGE_UPDATE,
                         0x01, 0x0000, 0x0000, 0, 0, 0, 0)
    hid_set_feature(dev, report)
    print("Backlight off.")


def cmd_reset(dev):
    """Re-enable autonomous (device-default) mode."""
    hid_set_feature(dev, bytes([REPORT_LAMP_CONTROL, 0x01]))
    print("Autonomous mode restored (device default).")


def cmd_info(dev):
    """Show device info and lamp attributes."""
    print(f"Device: {dev}")
    data = hid_get_feature(dev, REPORT_LAMP_ATTRIBUTES)
    lamp_count = struct.unpack_from("<H", data, 1)[0]
    print(f"Lamp count: {lamp_count}")
    print(f"Raw attributes: {data[:20].hex()}")


def cmd_save(r, g, b, intensity, name="default"):
    """Save a color preset to config."""
    cfg = load_config()
    presets = cfg.setdefault("presets", {})
    presets[name] = {"r": r, "g": g, "b": b, "intensity": intensity}
    save_config(cfg)
    label = f"preset '{name}'" if name != "default" else "default color"
    print(f"Saved {label}: rgb({r}, {g}, {b}) intensity={intensity}")


def cmd_restore(dev, name="default"):
    """Restore a saved color preset."""
    cfg = load_config()
    presets = cfg.get("presets", {})
    if name not in presets:
        if name == "default":
            print("No saved color. Use 'kbd-rgb save' after setting a color.", file=sys.stderr)
        else:
            print(f"No preset named '{name}'. Use 'kbd-rgb presets' to list.", file=sys.stderr)
        sys.exit(1)
    p = presets[name]
    cmd_set(dev, p["r"], p["g"], p["b"], p.get("intensity", 255), quiet=True)
    label = f"preset '{name}'" if name != "default" else "saved color"
    print(f"Restored {label}: rgb({p['r']}, {p['g']}, {p['b']})")


def cmd_presets():
    """List saved presets."""
    cfg = load_config()
    presets = cfg.get("presets", {})
    if not presets:
        print("No saved presets. Use 'kbd-rgb set ... --save [NAME]' to create one.")
        return
    for name, p in presets.items():
        hex_color = f"#{p['r']:02x}{p['g']:02x}{p['b']:02x}"
        print(f"  {name:16s} {hex_color}  rgb({p['r']}, {p['g']}, {p['b']})  intensity={p.get('intensity', 255)}")


def _udevadm_path():
    return shutil.which("udevadm") or "/usr/bin/udevadm"


def _systemctl_path():
    return shutil.which("systemctl") or "/usr/bin/systemctl"


def _build_udev_rule_content():
    rule_lines = []
    for vid, pid in KNOWN_DEVICES:
        vid_lower = vid.lower()
        pid_lower = pid.lower()
        vid_upper_short = vid.upper()
        pid_upper_short = pid.upper()
        vid_upper = vid.upper().rjust(8, "0")
        pid_upper = pid.upper().rjust(8, "0")
        rule_lines.append(
            f'SUBSYSTEM=="hidraw", KERNEL=="hidraw*", '
            f'ATTRS{{idVendor}}=="{vid_lower}", ATTRS{{idProduct}}=="{pid_lower}", '
            f'MODE="0660", TAG+="uaccess"'
        )
        rule_lines.append(
            f'SUBSYSTEM=="hidraw", KERNEL=="hidraw*", '
            f'ENV{{HID_ID}}=="*:{vid_upper}:{pid_upper}", '
            f'MODE="0660", TAG+="uaccess"'
        )
        rule_lines.append(
            f'SUBSYSTEM=="hidraw", KERNEL=="hidraw*", '
            f'KERNELS=="*:{vid_upper_short}:{pid_upper_short}.*", '
            f'MODE="0660", TAG+="uaccess"'
        )
    return (
        "# udev rule for asus-kbd-rgb: allow logged-in users to control keyboard RGB\n"
        + "\n".join(rule_lines)
        + "\n"
    )


def cmd_install(with_service=False):
    """Install binary + udev rule (+ optional systemd restore service)."""
    if os.geteuid() != 0:
        self_path = _self_path()
        print("Error: 'install' must be run as root.", file=sys.stderr)
        print(f"  sudo {self_path} install", file=sys.stderr)
        sys.exit(1)

    # Install script to /usr/local/bin
    self_path = Path(_self_path())
    if self_path.resolve() != INSTALL_PATH.resolve():
        shutil.copy2(str(self_path), str(INSTALL_PATH))
        INSTALL_PATH.chmod(0o755)
        print(f"Installed {INSTALL_PATH}")
    else:
        print(f"Already installed at {INSTALL_PATH}")
    if LEGACY_INSTALL_PATH.exists():
        try:
            if LEGACY_INSTALL_PATH.is_symlink() or LEGACY_INSTALL_PATH.is_file():
                LEGACY_INSTALL_PATH.unlink()
                print(f"Removed legacy install: {LEGACY_INSTALL_PATH}")
        except OSError as e:
            print(f"Warning: Could not remove {LEGACY_INSTALL_PATH}: {e}")

    RULE_PATH.write_text(_build_udev_rule_content())
    print(f"Installed udev rule: {RULE_PATH}")

    udevadm = _udevadm_path()
    if Path(udevadm).exists():
        subprocess.run([udevadm, "control", "--reload-rules"], check=False)
        subprocess.run([udevadm, "trigger"], check=False)
        print("udev rules reloaded.")
    else:
        print("Warning: udevadm not found; reload udev rules manually.")

    if with_service:
        SERVICE_PATH.write_text(SERVICE_CONTENT)
        SLEEP_HOOK_PATH.write_text(SLEEP_HOOK_CONTENT)
        SLEEP_HOOK_PATH.chmod(0o755)
        print(f"Installed systemd service: {SERVICE_PATH}")
        print(f"Installed systemd sleep hook: {SLEEP_HOOK_PATH}")
        systemctl = _systemctl_path()
        if Path(systemctl).exists():
            subprocess.run([systemctl, "daemon-reload"], check=False)
            subprocess.run([systemctl, "enable", "asus-kbd-rgb-restore.service"], check=False)
            print("Enabled asus-kbd-rgb-restore.service")
        else:
            print("Warning: systemctl not found; enable the service manually if needed.")

    print("")
    print("Log out and back in (or reboot) for the udev rule to take effect.")
    print("After that, you can use 'kbd-rgb' without sudo.")
    if with_service:
        print("The service restores saved colors on boot as root.")
        print("Resume restore is handled by a systemd-sleep hook as root.")
        print("It does not replace the udev rule for normal user commands.")
        print("To configure persistent color, run:")
        print("  sudo kbd-rgb set '#RRGGBB' --save")


def cmd_setup():
    """Backward-compatible alias for install."""
    cmd_install(with_service=False)


def cmd_uninstall(remove_service=False):
    """Remove installed files."""
    if os.geteuid() != 0:
        self_path = _self_path()
        print("Error: 'uninstall' must be run as root.", file=sys.stderr)
        print(f"  sudo {self_path} uninstall", file=sys.stderr)
        sys.exit(1)

    removed_any = False
    for path in [INSTALL_PATH, LEGACY_INSTALL_PATH, RULE_PATH]:
        if path.exists():
            path.unlink()
            removed_any = True
            print(f"Removed {path}")
    if remove_service and SERVICE_PATH.exists():
        systemctl = _systemctl_path()
        if Path(systemctl).exists():
            subprocess.run([systemctl, "disable", "--now", "asus-kbd-rgb-restore.service"], check=False)
        SERVICE_PATH.unlink()
        removed_any = True
        print(f"Removed {SERVICE_PATH}")
        if Path(systemctl).exists():
            subprocess.run([systemctl, "daemon-reload"], check=False)
    if remove_service and SLEEP_HOOK_PATH.exists():
        SLEEP_HOOK_PATH.unlink()
        removed_any = True
        print(f"Removed {SLEEP_HOOK_PATH}")
    udevadm = _udevadm_path()
    if Path(udevadm).exists():
        subprocess.run([udevadm, "control", "--reload-rules"], check=False)
        subprocess.run([udevadm, "trigger"], check=False)
    if not removed_any:
        print("Nothing to uninstall.")


# ── Color parsing ──────────────────────────────────────────────────────────────

def parse_color(args):
    """Parse color from arguments. Returns (r, g, b)."""
    if len(args) == 1:
        val = args[0]
        # Hex color: #RRGGBB or RRGGBB
        hex_val = val.lstrip("#")
        if len(hex_val) == 6:
            try:
                r = int(hex_val[0:2], 16)
                g = int(hex_val[2:4], 16)
                b = int(hex_val[4:6], 16)
                return r, g, b
            except ValueError:
                pass
        # Named color
        name = val.lower()
        if name in COLORS:
            return COLORS[name]
        print(f"Error: Unknown color '{val}'.", file=sys.stderr)
        print(f"Available colors: {', '.join(sorted(COLORS))}", file=sys.stderr)
        print("Or use: #RRGGBB, or three values: R G B (0-255)", file=sys.stderr)
        sys.exit(1)
    elif len(args) == 3:
        try:
            r, g, b = int(args[0]), int(args[1]), int(args[2])
        except ValueError:
            print("Error: RGB values must be integers (0-255).", file=sys.stderr)
            sys.exit(1)
        for name, val in [("Red", r), ("Green", g), ("Blue", b)]:
            if not 0 <= val <= 255:
                print(f"Error: {name} value {val} out of range (0-255).", file=sys.stderr)
                sys.exit(1)
        return r, g, b
    else:
        print("Error: Specify color as '#RRGGBB', a color name, or 'R G B'.", file=sys.stderr)
        sys.exit(1)


def _validate_intensity(value):
    """Validate and return intensity as int in range 0-255."""
    try:
        v = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: '{value}'")
    if not 0 <= v <= 255:
        raise argparse.ArgumentTypeError(f"intensity must be 0-255, got {v}")
    return v


# ── CLI ────────────────────────────────────────────────────────────────────────

def build_parser():
    parser = argparse.ArgumentParser(
        prog="kbd-rgb",
        description="Control RGB keyboard backlight on ASUS laptops.",
        epilog=(
            "examples:\n"
            "  kbd-rgb set red               Set color to red\n"
            "  kbd-rgb set #ff6600           Set color using hex code\n"
            "  kbd-rgb set 255 100 0         Set color using RGB values\n"
            "  kbd-rgb set blue --save       Set color and save as default\n"
            "  kbd-rgb set cyan --save work  Set color and save as 'work' preset\n"
            "  kbd-rgb off                   Turn off backlight\n"
            "  kbd-rgb reset                 Restore device default\n"
            "  kbd-rgb restore               Restore saved default color\n"
            "  kbd-rgb restore work          Restore 'work' preset\n"
            "  sudo kbd-rgb install          Install binary + udev rule\n"
            "  sudo kbd-rgb install --with-service  Also install restore service\n"
            "  sudo kbd-rgb uninstall --with-service Remove everything\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    sub = parser.add_subparsers(dest="command", metavar="command")

    # set
    p_set = sub.add_parser("set", help="Set keyboard color")
    p_set.add_argument("color", nargs="+", help="Color: name, #RRGGBB, or R G B")
    p_set.add_argument("-i", "--intensity", type=_validate_intensity, default=255,
                       help="Intensity 0-255 (default: 255)")
    p_set.add_argument("-s", "--save", nargs="?", const="default", default=None,
                       metavar="NAME", help="Save color (optionally as named preset)")

    # off
    sub.add_parser("off", help="Turn off backlight")

    # reset
    sub.add_parser("reset", help="Restore device default (autonomous mode)")

    # info
    sub.add_parser("info", help="Show device and lamp information")

    # save
    p_save = sub.add_parser("save", help="Save current/last color as default")
    p_save.add_argument("name", nargs="?", default="default", help="Preset name")

    # restore
    p_restore = sub.add_parser("restore", help="Restore a saved color")
    p_restore.add_argument("name", nargs="?", default="default", help="Preset name")

    # presets
    sub.add_parser("presets", help="List saved presets")

    # colors
    sub.add_parser("colors", help="List available color names")

    # install
    p_install = sub.add_parser("install", help="Install binary + udev rule (requires sudo)")
    p_install.add_argument("--with-service", action="store_true",
                           help="Also install and enable restore service")

    # setup (alias)
    sub.add_parser("setup", help="Alias for 'install' (deprecated)")

    # uninstall
    p_uninstall = sub.add_parser("uninstall", help="Remove installed files (requires sudo)")
    p_uninstall.add_argument("--with-service", action="store_true",
                             help="Also disable/remove restore service")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Commands that don't need the device
    if args.command == "install":
        cmd_install(with_service=args.with_service)
        return
    if args.command == "setup":
        cmd_setup()
        return
    if args.command == "uninstall":
        cmd_uninstall(remove_service=args.with_service)
        return
    if args.command == "presets":
        cmd_presets()
        return
    if args.command == "colors":
        print("Available color names:")
        for name, (r, g, b) in sorted(COLORS.items()):
            print(f"  {name:12s} #{r:02x}{g:02x}{b:02x}")
        return

    # Commands that need the device
    dev = require_device()

    if args.command == "info":
        cmd_info(dev)
    elif args.command == "off":
        cmd_off(dev)
    elif args.command == "reset":
        cmd_reset(dev)
    elif args.command == "set":
        r, g, b = parse_color(args.color)
        cmd_set(dev, r, g, b, args.intensity)
        if args.save is not None:
            cmd_save(r, g, b, args.intensity, args.save)
    elif args.command == "save":
        cfg = load_config()
        last = cfg.get("last_color")
        if not last:
            print("No color has been set yet. Use 'kbd-rgb set' first.", file=sys.stderr)
            sys.exit(1)
        cmd_save(last["r"], last["g"], last["b"], last.get("intensity", 255), args.name)
    elif args.command == "restore":
        cmd_restore(dev, args.name)


if __name__ == "__main__":
    main()
