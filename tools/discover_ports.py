#!/usr/bin/env python3
"""List the NICs on this host and map the 10G optical ports to simulated modules.

usage: discover_ports.py [--config configs/sim-16.conf] [--assign] [--write-network-plan FILE]

Read-only by default: prints every physical port with its driver, PCI address, link state and speed,
marks which ones are usable 10G optical ports, and shows which module each configured interface
belongs to. With --assign, rows whose tx_iface is 'unassigned' are filled with the next free 10G
optical port, in PCI-address order (so the card slot decides the numbering, not the udev name).

Port discovery reads sysfs/ethtool only; it never changes the network configuration.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

UNASSIGNED = "unassigned"
MGMT_HINT = ("eno", "wl")  # on-board / wireless ports are never data ports


@dataclass(frozen=True)
class Port:
    name: str
    pci: str
    driver: str
    carrier: bool
    speed_mbps: int
    ten_gig: bool
    fibre: bool

    @property
    def usable(self) -> bool:
        return self.ten_gig and not self.name.startswith(MGMT_HINT)


def read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def supported_modes(name: str) -> str:
    result = subprocess.run(["ethtool", name], capture_output=True, text=True)
    text = result.stdout
    section = re.search(r"Supported link modes:(.*?)(?:Supported pause|Supported FEC|Advertised)", text, re.S)
    return (section.group(1) if section else "") + " " + (re.search(r"Supported ports:.*", text) or [""])[0]


def list_ports(sys_net: Path = Path("/sys/class/net")) -> list[Port]:
    ports = []
    for entry in sorted(sys_net.iterdir()):
        device = entry / "device"
        if entry.name == "lo" or not device.exists():
            continue  # loopback, bridges, veth ... have no PCI device
        pci = device.resolve().name
        driver = (device / "driver").resolve().name if (device / "driver").exists() else "?"
        modes = supported_modes(entry.name)
        speed = read(entry / "speed")
        ports.append(Port(
            name=entry.name, pci=pci, driver=driver,
            carrier=read(entry / "carrier") == "1",
            speed_mbps=int(speed) if speed.lstrip("-").isdigit() else -1,
            ten_gig=bool(re.search(r"10000base", modes)),
            fibre="FIBRE" in modes,
        ))
    return sorted(ports, key=lambda p: p.pci)


def table(ports: list[Port], owner: dict[str, str]) -> str:
    rows = [f"{'interface':16s} {'pci':13s} {'driver':7s} {'link':6s} {'speed':8s} {'10G':4s} {'role / module'}"]
    for p in ports:
        link = "up" if p.carrier else "down"
        speed = f"{p.speed_mbps}M" if p.speed_mbps > 0 else "-"
        role = owner.get(p.name, "data port, free" if p.usable else "not a 10G data port")
        rows.append(f"{p.name:16s} {p.pci:13s} {p.driver:7s} {link:6s} {speed:8s} {'yes' if p.ten_gig else 'no':4s} {role}")
    return "\n".join(rows)


def assign(lines: list[str], free: list[str]) -> tuple[list[str], list[tuple[int, str]]]:
    """Fill 'unassigned' rows with the free ports in order; returns the new lines and (module, iface) pairs."""
    queue = list(free)
    out, filled = [], []
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if len(fields) == 8 and fields[1] == UNASSIGNED:
            if not queue:
                raise ValueError(f"module {fields[0]} needs a port but no free 10G optical port is left")
            iface = queue.pop(0)
            filled.append((int(fields[0]), iface))
            line = line.replace(UNASSIGNED, iface, 1)
        out.append(line)
    return out, filled


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=root / "configs" / "sim-16.conf")
    parser.add_argument("--assign", action="store_true", help="fill 'unassigned' tx_iface fields in the config")
    parser.add_argument("--require-link", action="store_true", help="exit 1 unless every configured interface has link")
    args = parser.parse_args()

    ports = list_ports()
    lines = args.config.read_text(encoding="utf-8").splitlines()
    owner: dict[str, str] = {}
    configured: dict[str, int] = {}
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if len(fields) == 8 and fields[1] != UNASSIGNED:
            owner[fields[1]] = f"module {fields[0]}"
            configured[fields[1]] = int(fields[0])

    print(table(ports, owner))
    names = {p.name for p in ports}
    problems = []
    for iface, module in configured.items():
        if iface not in names:
            problems.append(f"module {module}: interface {iface} is configured but does not exist on this host")
    free = [p.name for p in ports if p.usable and p.name not in owner]
    pending = [f.split()[0] for f in (l.split("#", 1)[0] for l in lines) if len(f.split()) == 8 and f.split()[1] == UNASSIGNED]
    print(f"\n{len(configured)} module(s) have an interface, {len(pending)} still unassigned, {len(free)} free 10G port(s).")

    if args.assign:
        if not pending:
            print("nothing to assign")
        else:
            new_lines, filled = assign(lines, free)
            args.config.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            for module, iface in filled:
                print(f"assigned module {module} -> {iface}")
    elif pending:
        print(f"{len(pending)} module(s) need a port: run with --assign once the NICs are installed")
        if len(free) < len(pending):
            problems.append(f"{len(pending)} modules are unassigned but only {len(free)} free 10G port(s) exist")

    if args.require_link:
        by_name = {p.name: p for p in ports}
        for iface, module in configured.items():
            if iface in by_name and not by_name[iface].carrier:
                problems.append(f"module {module}: {iface} has no link (check fibre and transceivers)")
    for problem in problems:
        print(f"PROBLEM: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(f"discover_ports failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
