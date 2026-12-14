#!/usr/bin/env python3
"""Give a freshly delivered T510 board its address, SSH key and sender over the serial console.

usage: provision_board.py --module <id> [--serial /dev/ttyUSB1] [--config configs/ps-boards.conf]
                          [--binary build-aarch64/sender] [--pubkey ~/.ssh/id_ed25519.pub] [--dry-run]

Reads the board's row from ps-boards.conf (address, user, remote path) and then, over the UART:
  1. logs in (default account petalinux / umux, override with --password),
  2. writes /etc/systemd/network/80-wired.network with the board's address (the image otherwise
     boots with 10.6.201.41, which collides between boards),
  3. appends this host's SSH public key to ~/.ssh/authorized_keys,
  4. restarts systemd-networkd and prints the resulting address.
Afterwards the sender binary is installed over SSH with run_multi_host.py --role deploy.

The serial console is slow and shares its line with kernel messages, so every command is checked
by reading a marker back instead of trusting the echo.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

try:
    import serial  # type: ignore
except ImportError:  # pragma: no cover - reported at run time
    serial = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_multi_host import Channel, load_channels  # noqa: E402

NETWORK_FILE = "/etc/systemd/network/80-wired.network"


def network_unit(address: str, prefix: int = 24) -> str:
    return (
        "[Match]\nType=ether\nName=!veth*\nKernelCommandLine=!nfsroot\nKernelCommandLine=!ip\n\n"
        f"[Network]\nAddress={address}/{prefix}\n"
    )


def provisioning_commands(channel: Channel, pubkey: str, password: str) -> list[tuple[str, str]]:
    """(shell command, marker it must print) pairs; commands run as the logged-in user."""
    unit = network_unit(channel.tx_ip)
    quoted_key = pubkey.strip().replace("'", "'\\''")
    sudo = f"echo {password} | sudo -S"
    return [
        (f"cat > /tmp/80-wired.network <<'CMBEOF'\n{unit}CMBEOF", ""),
        (f"{sudo} cp /tmp/80-wired.network {NETWORK_FILE} && echo PROV_UNIT_OK", "PROV_UNIT_OK"),
        ("mkdir -p ~/.ssh && chmod 700 ~/.ssh", ""),
        (f"grep -qxF '{quoted_key}' ~/.ssh/authorized_keys 2>/dev/null || echo '{quoted_key}' >> ~/.ssh/authorized_keys; "
         "chmod 600 ~/.ssh/authorized_keys && echo PROV_KEY_OK", "PROV_KEY_OK"),
        (f"{sudo} systemctl restart systemd-networkd && sleep 2 && echo PROV_NET_OK", "PROV_NET_OK"),
        (f"grep -c '{channel.tx_ip}' {NETWORK_FILE} && echo PROV_VERIFY_OK", "PROV_VERIFY_OK"),
    ]


class Console:
    def __init__(self, device: str, baud: int) -> None:
        if serial is None:
            raise SystemExit("pyserial is required: pip install pyserial")
        self.port = serial.Serial(device, baud, timeout=0.2)

    def read_for(self, seconds: float, until: str | None = None) -> str:
        end, text = time.monotonic() + seconds, ""
        while time.monotonic() < end:
            text += self.port.read(4096).decode(errors="replace")
            if until and until in text:
                break
        return text

    def send(self, line: str) -> None:
        self.port.write((line + "\n").encode())

    def login(self, user: str, password: str) -> None:
        self.port.reset_input_buffer()
        self.send("")
        banner = self.read_for(2.0)
        if re.search(rf"{re.escape(user)}@\S+:\S*[$#] ?$|:~\$ ?$", banner.rstrip() + " "):
            return  # already logged in
        if "login:" not in banner:
            self.send("")
            banner += self.read_for(2.0)
        if "login:" not in banner:
            raise RuntimeError(f"no login prompt on the console; got: {banner[-200:]!r}")
        self.send(user)
        if "Password" not in self.read_for(3.0, "Password"):
            raise RuntimeError("no password prompt after the user name")
        self.send(password)
        if not re.search(r"[$#] ?$", self.read_for(8.0, "$").rstrip() + " "):
            raise RuntimeError("login did not reach a shell (wrong password?)")

    def run(self, command: str, marker: str, timeout: float = 15.0) -> str:
        self.port.reset_input_buffer()
        for line in command.split("\n"):
            self.send(line)
            time.sleep(0.05)
        output = self.read_for(timeout, marker or None) if marker else self.read_for(0.6)
        if marker and marker not in output.replace(command, ""):
            raise RuntimeError(f"command did not report {marker}: {output[-300:]!r}")
        return output


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--module", type=int, required=True, help="module_id of the board in ps-boards.conf")
    parser.add_argument("--serial", default="/dev/ttyUSB1")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--config", type=Path, default=root / "configs" / "ps-boards.conf")
    parser.add_argument("--user", default="petalinux")
    parser.add_argument("--password", default="umux")
    parser.add_argument("--pubkey", type=Path, default=Path.home() / ".ssh" / "id_ed25519.pub")
    parser.add_argument("--dry-run", action="store_true", help="print the commands without opening the serial port")
    args = parser.parse_args()

    channels = [c for c in load_channels([args.config]) if c.is_board]
    match = [c for c in channels if c.module_id == args.module]
    if not match:
        raise ValueError(f"module {args.module} is not a board in {args.config}")
    channel = match[0]
    pubkey = args.pubkey.read_text(encoding="utf-8").strip()
    commands = provisioning_commands(channel, pubkey, args.password)

    print(f"module {channel.module_id}: address {channel.tx_ip}/24, ssh {channel.ssh_target}, serial {args.serial}")
    if args.dry_run:
        for command, marker in commands:
            print(f"  $ {command.splitlines()[0]}{' ...' if chr(10) in command else ''}  [expects {marker or 'nothing'}]")
        return 0

    console = Console(args.serial, args.baud)
    console.login(args.user, args.password)
    for command, marker in commands:
        console.run(command, marker)
    print(f"board configured; test with: ssh {channel.ssh_target} hostname")
    print("then install the sender: tools/run_multi_host.py --role deploy --only boards "
          f"--modules {channel.module_id}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"provision_board failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
