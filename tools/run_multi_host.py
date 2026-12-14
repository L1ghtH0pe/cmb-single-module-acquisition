#!/usr/bin/env python3
"""Run all configured CMB modules for a multi-host deployment (the 19-module test plan).

A module is one of:
  - a simulated sender process on the sender host        (config row with 8 fields)
  - a real Zynq PS-side board whose sender is run over SSH (config row with 7 fields)

Config rows (module_id and port must be unique across all --config files):
  module_id tx_iface rx_iface tx_ip rx_ip port tx_namespace rx_namespace         simulated
  module_id ssh_host ssh_user board_ip rx_ip port remote_sender_path             Zynq board

Roles:
  check     verify local executables, board reachability and the sender binary on each board
  deploy    scp the cross-compiled aarch64 sender to every board
  prepare   generate one source .bin per module with frame_gen (report compares against these)
  receiver  control host: start one receiver per module
  sender    sender host: start every simulated sender locally and every board sender over SSH
            (replaying --source-dir files, or generating the same stream with --generate)
  report    control host: compare received data with the source files, write report.csv/report.md
  run       single host: prepare + receiver + sender + report in one command (bench / rehearsal)

--only sim|boards restricts any role to one kind of module, so the three machines of the real
setup can each run their own part: the control host runs receiver/report for everything, the
sender host runs sender --only sim, and a host with SSH access to the boards runs sender --only boards.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

FRAME_BYTES = 4 + 44 + 1704 * 4 + 4  # CMB v3 wire frame
DEFAULT_RATE_HZ = 200
RATE_TOLERANCE = 0.02  # frame rate must be within +-2% of --rate-hz
RECEIVER_GRACE_S = 30.0  # run role: how long receivers may keep draining after every sender has exited
SSH_OPTS = ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]


@dataclass(frozen=True)
class Channel:
    module_id: int
    tx_iface: str
    rx_iface: str
    tx_ip: str
    rx_ip: str
    port: int
    tx_namespace: str | None
    rx_namespace: str | None
    ssh_target: str | None = None         # user@host; set only for a real Zynq board
    remote_executable: str | None = None  # path of the sender binary on that board

    @property
    def is_board(self) -> bool:
        return self.ssh_target is not None


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def exe_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def optional_field(value: str) -> str | None:
    return None if value in {"-", "none", "None"} else value


def parse_config(path: Path) -> list[Channel]:
    channels: list[Channel] = []
    seen_ids: set[int] = set()
    seen_ports: set[int] = set()
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) not in (7, 8):
            raise ValueError(f"{path}:{line_number}: expected 8 fields (simulated module) or 7 fields (Zynq board)")
        board = len(fields) == 7
        module_id = int(fields[0])
        port = int(fields[5])
        if not 0 <= module_id <= 65535:
            raise ValueError(f"{path}:{line_number}: module_id must be in 0..65535")
        if not 1 <= port <= 65535:
            raise ValueError(f"{path}:{line_number}: port must be in 1..65535")
        if module_id in seen_ids:
            raise ValueError(f"{path}:{line_number}: duplicate module_id {module_id}")
        if port in seen_ports:
            raise ValueError(f"{path}:{line_number}: duplicate port {port}")
        for label, value in (("board_ip" if board else "tx_ip", fields[3]), ("rx_ip", fields[4])):
            try:
                ipaddress.IPv4Address(value)
            except ipaddress.AddressValueError as exc:
                raise ValueError(f"{path}:{line_number}: invalid {label} {value!r}") from exc
        seen_ids.add(module_id)
        seen_ports.add(port)
        if board:
            channels.append(Channel(
                module_id=module_id, tx_iface="zynq-ps", rx_iface="-", tx_ip=fields[3], rx_ip=fields[4], port=port,
                tx_namespace=None, rx_namespace=None,
                ssh_target=f"{fields[2]}@{fields[1]}", remote_executable=fields[6],
            ))
        else:
            channels.append(Channel(
                module_id=module_id, tx_iface=fields[1], rx_iface=fields[2], tx_ip=fields[3], rx_ip=fields[4], port=port,
                tx_namespace=optional_field(fields[6]), rx_namespace=optional_field(fields[7]),
            ))
    if not channels:
        raise ValueError(f"{path}: no channels configured")
    return channels


def load_channels(paths: list[Path], expect_modules: int | None = None) -> list[Channel]:
    """Parse every config file; module_id and port must be unique across all of them."""
    channels: list[Channel] = []
    seen_ids: dict[int, Path] = {}
    seen_ports: dict[int, Path] = {}
    for path in paths:
        for channel in parse_config(path):
            if channel.module_id in seen_ids:
                raise ValueError(f"duplicate module_id {channel.module_id} in {path} and {seen_ids[channel.module_id]}")
            if channel.port in seen_ports:
                raise ValueError(f"duplicate port {channel.port} in {path} and {seen_ports[channel.port]}")
            seen_ids[channel.module_id] = path
            seen_ports[channel.port] = path
            channels.append(channel)
    if expect_modules is not None and len(channels) != expect_modules:
        raise ValueError(f"expected {expect_modules} modules, the config files define {len(channels)}")
    return sorted(channels, key=lambda c: c.module_id)


def parse_module_list(text: str) -> set[int]:
    """'0,3-6,9' -> {0, 3, 4, 5, 6, 9}"""
    modules: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        low, _, high = part.partition("-")
        first, last = int(low), int(high or low)
        if first > last:
            raise ValueError(f"--modules: empty range {part!r}")
        modules.update(range(first, last + 1))
    if not modules:
        raise ValueError("--modules: no module ids given")
    return modules


def select_channels(channels: list[Channel], only: str, modules: set[int] | None = None) -> list[Channel]:
    chosen = [c for c in channels if only == "all" or (c.is_board if only == "boards" else not c.is_board)]
    if modules is not None:
        unknown = sorted(modules - {c.module_id for c in channels})
        if unknown:
            raise ValueError(f"--modules: not in the config files: {unknown}")
        chosen = [c for c in chosen if c.module_id in modules]
    if not chosen:
        raise ValueError(f"no module left after --only {only}" + (f" --modules {sorted(modules)}" if modules else ""))
    return chosen


def source_file(source_dir: Path, channel: Channel) -> Path:
    return source_dir / f"source-m{channel.module_id:03d}.bin"


def command_for(channel: Channel, role: str, executable: Path, frames: int, timing_log: bool, save_sent: bool = False,
                rate_hz: int = DEFAULT_RATE_HZ, source_dir: Path | None = None, generate: bool = False) -> list[str]:
    if role == "receiver":
        command = [
            str(executable), str(channel.port), str(frames), channel.rx_ip,
            "--module-id", str(channel.module_id), "--rate-hz", str(rate_hz),
        ]
        namespace = channel.rx_namespace
    else:
        # A board has no copy of the source files, so it always generates the same stream frame_gen wrote.
        command = [
            channel.remote_executable if channel.is_board else str(executable),
            channel.rx_ip, str(channel.port), str(frames),
            "--module-id", str(channel.module_id), "--bind-host", channel.tx_ip, "--rate-hz", str(rate_hz),
        ]
        namespace = channel.tx_namespace
        if generate or (channel.is_board and source_dir is not None):
            command.extend(["--gen-pattern", "random", "--seed", str(channel.module_id + 1)])
        elif source_dir is not None:
            command.extend(["--input", str(source_file(source_dir, channel))])
        if save_sent:
            command.extend(["--save-sent", "captures/sent"])
    if timing_log:
        command.extend(["--timing-log", "logs/timing.csv"])
    if role != "receiver" and channel.is_board:
        return ["ssh", *SSH_OPTS, channel.ssh_target, shlex.join(command)]
    if namespace:
        command = ["ip", "netns", "exec", namespace, *command]
    return command


def parse_args() -> argparse.Namespace:
    root = project_root()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--role", choices=("check", "deploy", "prepare", "receiver", "sender", "report", "run"), required=True)
    parser.add_argument("--config", type=Path, action="append",
                        help="module config file; repeat to combine (default: configs/sim-16.conf + configs/ps-boards.conf = 19 modules)")
    parser.add_argument("--only", choices=("all", "sim", "boards"), default="all",
                        help="restrict the role to simulated modules or Zynq boards (default all)")
    parser.add_argument("--modules", help="only these module ids, e.g. 0,3-6,9 (default: every configured module)")
    parser.add_argument("--ports", action="store_true",
                        help="check: also verify every simulated module's transmit port (run this on the simulation host)")
    parser.add_argument("--expect-modules", type=int, help="fail unless the config files define exactly this many modules (19)")
    parser.add_argument("--frames", type=int, default=1000, help="frames per module (12 h at 200 Hz: 8640000)")
    parser.add_argument("--rate-hz", type=int, default=DEFAULT_RATE_HZ, help="frame rate per module (default 200)")
    parser.add_argument("--source-dir", type=Path,
                        help="prepare: write source files here; sender: replay them; report: compare against them")
    parser.add_argument("--generate", action="store_true",
                        help="sender: generate the stream frame_gen would write (no source files needed on the sender host)")
    parser.add_argument("--build-dir", type=Path, default=root / "build")
    parser.add_argument("--binary", type=Path, default=root / "build-aarch64" / "sender",
                        help="deploy: cross-compiled aarch64 sender to copy to every board")
    parser.add_argument("--output", type=Path, default=Path("/tmp/cmb-multi-host"))
    parser.add_argument("--timing-log", action="store_true", help="write per-frame timing CSV files")
    parser.add_argument("--save-sent", action="store_true", help="sender: also save sent frames to captures/sent for frame_compare")
    parser.add_argument("--dry-run", action="store_true", help="validate and print commands without starting processes")
    args = parser.parse_args()
    if not args.config:
        args.config = [root / "configs" / "sim-16.conf", root / "configs" / "ps-boards.conf"]
    return args


def stop_processes(processes: list[subprocess.Popen[str]]) -> None:
    for process in processes:
        if process.poll() is None:
            process.terminate()
    deadline = time.monotonic() + 3.0
    for process in processes:
        if process.poll() is None:
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def check_disk(path: Path, needed_bytes: int, what: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    if free < needed_bytes:
        raise OSError(f"{what} needs {needed_bytes / 1e9:.1f} GB under {path}, only {free / 1e9:.1f} GB free")


def run_parallel(jobs: list, workers: int) -> list:
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
        return list(pool.map(lambda job: job(), jobs))


def ssh_run(target: str, remote_command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["ssh", *SSH_OPTS, target, remote_command], capture_output=True, text=True, timeout=20)


def check_sim_port(channel: Channel) -> tuple[bool, str]:
    """One simulated module's transmit port on this host: present, link up, owns tx_ip, routes out of
    itself, and reaches the receiver when pinging from tx_ip. Returns (ok, one-line description)."""
    iface = channel.tx_iface
    if iface in ("unassigned", "-"):
        return False, f"no interface assigned (run tools/discover_ports.py --assign)"
    sys_path = Path("/sys/class/net") / iface
    if not sys_path.exists():
        return False, f"interface {iface} does not exist on this host"
    carrier = sys_path / "carrier"
    if not carrier.exists() or carrier.read_text().strip() != "1":
        return False, f"{iface}: no link (fibre, transceiver or switch port)"
    addresses = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface], capture_output=True, text=True).stdout
    if f"{channel.tx_ip}/" not in addresses:
        return False, f"{iface}: does not carry {channel.tx_ip} (run tools/setup-bench-network.sh sender)"
    route = subprocess.run(["ip", "route", "get", channel.rx_ip, "from", channel.tx_ip], capture_output=True, text=True).stdout
    match = re.search(r"\bdev (\S+)", route)
    if not match or match.group(1) != iface:
        return False, f"{iface}: traffic from {channel.tx_ip} leaves via {match.group(1) if match else '?'} (policy route missing)"
    ping = subprocess.run(["ping", "-c", "2", "-W", "1", "-I", channel.tx_ip, channel.rx_ip], capture_output=True, text=True)
    if ping.returncode != 0:
        return False, f"{iface}: {channel.rx_ip} does not answer pings from {channel.tx_ip}"
    speed = (sys_path / "speed").read_text().strip() if (sys_path / "speed").exists() else "?"
    return True, f"{iface} {channel.tx_ip} link {speed} Mb/s, route and ping to {channel.rx_ip} ok"


def check(args: argparse.Namespace, channels: list[Channel]) -> int:
    """Local executables plus, for every Zynq board, ping / ssh / remote sender binary;
    with --ports also every simulated module's transmit port on this host."""
    ok = True
    names = ["receiver", "frame_gen", "frame_compare"] + (["sender"] if any(not c.is_board for c in channels) else [])
    for name in names:
        path = (args.build_dir / exe_name(name)).resolve()
        present = path.is_file()
        ok &= present
        print(f"{name:14s} {'ok' if present else 'MISSING'}  {path}")

    def check_board(channel: Channel) -> dict[str, object]:
        host = channel.ssh_target.split("@", 1)[1]
        ping = subprocess.run(["ping", "-c", "2", "-W", "2", host], capture_output=True, text=True)
        try:
            ssh = ssh_run(channel.ssh_target, "echo ok")
            binary = ssh_run(channel.ssh_target, f"test -x {shlex.quote(channel.remote_executable)}")
            ssh_ok = ssh.returncode == 0 and ssh.stdout.strip() == "ok"
            binary_ok = binary.returncode == 0
        except subprocess.TimeoutExpired:
            ssh_ok = binary_ok = False
        return {"channel": channel, "ping": ping.returncode == 0, "ssh": ssh_ok, "sender": binary_ok}

    boards = [c for c in channels if c.is_board]
    if boards:
        for result in run_parallel([lambda c=c: check_board(c) for c in boards], len(boards)):
            channel = result["channel"]
            ready = result["ping"] and result["ssh"] and result["sender"]
            ok &= ready
            print(f"module {channel.module_id:3d} {channel.ssh_target}: ping={'ok' if result['ping'] else 'FAIL'} "
                  f"ssh={'ok' if result['ssh'] else 'FAIL'} sender={'present' if result['sender'] else 'MISSING'} "
                  f"-> {'OK' if ready else 'NOT READY'}")
    if args.ports:
        sims = [c for c in channels if not c.is_board]
        for channel, (port_ok, text) in zip(sims, run_parallel([lambda c=c: check_sim_port(c) for c in sims], 8)):
            ok &= port_ok
            print(f"module {channel.module_id:3d} port: {text} -> {'OK' if port_ok else 'NOT READY'}")
    print(f"{len(channels)} module(s) selected ({sum(c.is_board for c in channels)} board, "
          f"{sum(not c.is_board for c in channels)} simulated): {'READY' if ok else 'NOT READY'}")
    return 0 if ok else 1


def file_md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def remote_md5(target: str, path: str) -> str | None:
    try:
        result = ssh_run(target, f"md5sum {shlex.quote(path)} 2>/dev/null")
    except subprocess.TimeoutExpired:
        return None
    fields = result.stdout.split()
    return fields[0] if result.returncode == 0 and fields else None


def install_remote(target: str, local: Path, remote: str, mode: str = "755") -> str | None:
    """Copy next to the target, rename into place, verify the md5; returns an error message or None.

    The rename needs write access to the directory only, so it also replaces a root-owned file and a
    binary that is currently running ("text file busy" would stop a plain scp overwrite)."""
    staging = remote + ".new"
    result = subprocess.run(["scp", "-q", *SSH_OPTS, str(local), f"{target}:{staging}"], capture_output=True, text=True)
    if result.returncode != 0:
        return result.stderr.strip() or "scp failed"
    quoted, quoted_staging = shlex.quote(remote), shlex.quote(staging)
    try:
        result = ssh_run(target, f"chmod {mode} {quoted_staging} && mv -f {quoted_staging} {quoted}")
    except subprocess.TimeoutExpired:
        return "install timed out"
    if result.returncode != 0:
        return result.stderr.strip() or "install failed"
    installed = remote_md5(target, remote)
    expected = file_md5(local)
    return None if installed == expected else f"md5 after install is {installed}, expected {expected}"


def deploy(args: argparse.Namespace, channels: list[Channel]) -> int:
    """Install the cross-compiled sender on every board (skipped where the md5 already matches)."""
    boards = [c for c in channels if c.is_board]
    if not boards:
        raise ValueError("deploy: no Zynq board modules selected")
    binary = args.binary.resolve()
    if args.dry_run:
        for channel in boards:
            print(f"install {binary} -> {channel.ssh_target}:{channel.remote_executable}")
        return 0
    if not binary.is_file():
        raise FileNotFoundError(f"missing cross-compiled binary: {binary}")
    expected = file_md5(binary)

    def deploy_one(channel: Channel) -> str | None:
        if remote_md5(channel.ssh_target, channel.remote_executable) == expected:
            return None
        return install_remote(channel.ssh_target, binary, channel.remote_executable)

    print(f"deploying {binary} (md5 {expected}) to {len(boards)} board(s)", flush=True)
    errors = run_parallel([lambda c=c: deploy_one(c) for c in boards], len(boards))
    for channel, error in zip(boards, errors):
        status = "ok" if error is None else f"FAILED: {error}"
        print(f"module {channel.module_id:3d} {channel.ssh_target}:{channel.remote_executable}: {status}")
    failed = sum(error is not None for error in errors)
    print(f"deployed {len(boards) - failed}/{len(boards)} boards")
    return 0 if not failed else 1


def prepare(args: argparse.Namespace, channels: list[Channel]) -> int:
    """Generate one reproducible source file per module (random pattern, seed = module_id + 1)."""
    if args.source_dir is None:
        raise ValueError("--role prepare requires --source-dir")
    source_dir = args.source_dir.resolve()
    gen = (args.build_dir / exe_name("frame_gen")).resolve()
    commands = [[str(gen), str(source_file(source_dir, c)), str(args.frames), "--module-id", str(c.module_id),
                 "--pattern", "random", "--seed", str(c.module_id + 1), "--rate-hz", str(args.rate_hz)]
                for c in channels]
    if args.dry_run:
        print("\n".join(shlex.join(c) for c in commands))
        return 0
    if not gen.is_file():
        raise FileNotFoundError(f"missing executable: {gen}")
    check_disk(source_dir, args.frames * FRAME_BYTES * len(channels), "source files")
    print(f"generating {len(channels)} source files of {args.frames} frames into {source_dir}", flush=True)
    results = run_parallel([lambda c=c: subprocess.run(c, capture_output=True, text=True) for c in commands], 4)
    failed = [(cmd, r) for cmd, r in zip(commands, results) if r.returncode != 0]
    for cmd, r in failed:
        print(f"frame_gen failed: {shlex.join(cmd)}\n{r.stderr}", file=sys.stderr)
    print(f"prepared {len(channels) - len(failed)}/{len(channels)} source files")
    return 0 if not failed else 1


def parse_compare(text: str) -> dict[str, str]:
    """Collect key=value pairs from the frame_compare summary lines."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith(("frame_bytes=", "expected_frames=", "actual_frames=", "identical=", "compared_bits=", "result=")):
            prefix = "actual_" if line.startswith("actual_frames=") else "expected_" if line.startswith("expected_frames=") else ""
            for key, value in re.findall(r"(\w+)=(\S+)", line):
                values[key if key.endswith("_frames") or not prefix else prefix + key] = value
    return values


def last_metrics(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    return rows[-1] if rows else {}


def report(args: argparse.Namespace, channels: list[Channel]) -> int:
    """Compare every module's received data with its source file and write the test record."""
    if args.source_dir is None:
        raise ValueError("--role report requires --source-dir")
    source_dir = args.source_dir.resolve()
    receiver_dir = args.output.resolve() / "receiver"
    compare = (args.build_dir / exe_name("frame_compare")).resolve()
    if not compare.is_file():
        raise FileNotFoundError(f"missing executable: {compare}")
    exits: dict[int, int] = {}
    summary_path = receiver_dir / "summary.json"
    if summary_path.exists():
        exits = {r["module_id"]: r["exit"] for r in json.loads(summary_path.read_text(encoding="utf-8")).get("results", [])}

    def check(channel: Channel) -> dict[str, object]:
        workdir = receiver_dir / f"module-{channel.module_id:03d}"
        result = subprocess.run([str(compare), str(source_file(source_dir, channel)), str(workdir / "captures" / "raw")],
                                capture_output=True, text=True)
        (workdir / "frame-compare.txt").write_text(result.stdout + result.stderr, encoding="utf-8")
        cmp = parse_compare(result.stdout)
        metrics = last_metrics(workdir / "logs" / "receiver-metrics.csv")
        frames = int(metrics.get("frame_count") or 0)
        span_us = int(metrics.get("recv_span_us") or 0)
        rate = (frames - 1) * 1e6 / span_us if frames > 1 and span_us > 0 else 0.0
        sent = int(cmp.get("expected_frames", 0))
        received = int(cmp.get("actual_frames", 0))
        missing = int(cmp.get("missing", sent))
        bit_errors = int(cmp.get("bit_errors", -1))
        checks = {
            "receiver_exit": exits.get(channel.module_id, 0) == 0,
            "frame_rate": abs(rate - args.rate_hz) <= RATE_TOLERANCE * args.rate_hz,
            "frame_count": sent == args.frames and received == sent,
            "frame_loss": missing == 0,
            "bit_errors": bit_errors == 0,
            "frame_compare": result.returncode == 0,
        }
        return {
            "module_id": channel.module_id, "kind": "board" if channel.is_board else "sim",
            "rate_hz": round(rate, 3), "sent_frames": sent, "received_frames": received,
            "missing_frames": missing, "frame_loss_rate": missing / sent if sent else 1.0, "bit_errors": bit_errors,
            "ber": cmp.get("ber", ""), "failed_checks": ",".join(k for k, ok in checks.items() if not ok),
            "pass": all(checks.values()),
        }

    rows = run_parallel([lambda c=c: check(c) for c in channels], 4)
    out = args.output.resolve()
    suffix = "" if args.only == "all" else f"-{args.only}"
    what = {"all": "联合", "sim": "数据模拟软件", "boards": "电子学（Zynq PS 端）"}[args.only]
    fields = list(rows[0].keys())
    with (out / f"report{suffix}.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    total_bits = sum(r["received_frames"] for r in rows) * FRAME_BYTES * 8
    total_errors = sum(max(0, r["bit_errors"]) for r in rows)
    total_sent = sum(r["sent_frames"] for r in rows)
    total_missing = sum(r["missing_frames"] for r in rows)
    passed = all(r["pass"] for r in rows)
    lines = [
        f"# {what}测试记录（{len(rows)} 路，{args.rate_hz} Hz，每路 {args.frames} 帧）", "",
        "| 模块号 | 类型 | 帧速率 (Hz) | 发出帧数 | 接收帧数 | 丢帧率 | 误码比特数 | 误码率 | 是否符合 |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in rows:
        lines.append(f"| {r['module_id']} | {'Zynq 板' if r['kind'] == 'board' else '模拟'} | {r['rate_hz']:.3f} | "
                     f"{r['sent_frames']} | {r['received_frames']} | "
                     f"{r['frame_loss_rate']:.3e} | {r['bit_errors']} | {r['ber']} | "
                     f"{'符合' if r['pass'] else '不符合（' + r['failed_checks'] + '）'} |")
    lines += ["", f"合计：发出 {total_sent} 帧，接收 {total_sent - total_missing} 帧，丢帧率 "
              f"{(total_missing / total_sent if total_sent else 1):.3e}；接收 {total_bits} 比特，误码 {total_errors} 比特，误码率 "
              f"{(total_errors / total_bits if total_bits else 0):.3e}", "", f"结论：{'通过' if passed else '不通过'}"]
    (out / f"report{suffix}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0 if passed else 1


def wait_receivers_ready(workdirs: list[Path], processes: list[subprocess.Popen[str]], timeout_s: float = 15.0,
                         announce: bool = True) -> None:
    deadline = time.monotonic() + timeout_s
    pending = list(zip(workdirs, processes))
    while pending and time.monotonic() < deadline:
        for item in list(pending):
            workdir, process = item
            if process.poll() is not None:
                raise OSError(f"receiver exited during startup: {workdir}")
            log = workdir / "logs" / "receiver-runtime.log"
            if log.exists() and "listening on" in log.read_text(encoding="utf-8", errors="replace"):
                pending.remove(item)
        time.sleep(0.05)
    if pending:
        raise OSError(f"{len(pending)} receivers not listening after {timeout_s:.0f} s")
    if announce:
        print(f"ready: {len(workdirs)} receivers listening; start the sender role now", flush=True)


@dataclass
class Running:
    role: str
    commands: list[list[str]]
    output: Path
    workdirs: list[Path] = field(default_factory=list)
    processes: list[subprocess.Popen[str]] = field(default_factory=list)
    handles: list = field(default_factory=list)


def start_role(args: argparse.Namespace, channels: list[Channel], role: str, commands: list[list[str]],
               runs: dict[str, Running]) -> Running:
    """Start one process per module for a role; registered in runs first so a failed launch is still cleaned up."""
    output = args.output.resolve() / role
    previous = [output / f"module-{c.module_id:03d}" / "captures" for c in channels
                if (output / f"module-{c.module_id:03d}" / "captures").exists()]
    if previous:
        raise OSError(f"{previous[0]} already exists; use a new --output so earlier results are not overwritten")
    output.mkdir(parents=True, exist_ok=True)
    if role == "receiver" or args.save_sent:
        check_disk(output, args.frames * FRAME_BYTES * len(channels), f"{role} captures")
    run = runs[role] = Running(role, commands, output)
    for channel, command in zip(channels, commands):
        workdir = output / f"module-{channel.module_id:03d}"
        (workdir / "logs").mkdir(parents=True, exist_ok=True)
        stdout = (workdir / f"{role}.stdout.log").open("w", encoding="utf-8")
        stderr = (workdir / f"{role}.stderr.log").open("w", encoding="utf-8")
        run.handles.extend((stdout, stderr))
        run.workdirs.append(workdir)
        run.processes.append(subprocess.Popen(command, cwd=workdir, stdout=stdout, stderr=stderr, text=True))
    return run


def wait_run(run: Running, channels: list[Channel], grace_s: float | None) -> list[dict[str, object]]:
    deadline = None if grace_s is None else time.monotonic() + grace_s
    results = []
    for channel, command, process in zip(channels, run.commands, run.processes):
        try:
            code = process.wait(timeout=None if deadline is None else max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            stop_processes([process])
            code = 124  # receiver never got all its frames
        results.append({
            "module_id": channel.module_id,
            "port": channel.port,
            "exit": code,
            "command": shlex.join(command),
            "status": "passed" if code == 0 else "failed",
        })
    return results


def plan_for(args: argparse.Namespace, channels: list[Channel], role: str, commands: list[list[str]]) -> dict[str, object]:
    return {
        "role": role,
        "frames": args.frames,
        "rate_hz": args.rate_hz,
        "config": [str(path.resolve()) for path in args.config],
        "channels": [{**asdict(channel), "command": shlex.join(command)} for channel, command in zip(channels, commands)],
    }


def run_roles(args: argparse.Namespace, channels: list[Channel], roles: list[str], source_dir: Path | None) -> int:
    """Start the given roles in order (receivers first), wait for them, write each role's summary.json."""
    sender_source = None if args.generate else source_dir
    commands = {role: [command_for(c, role, (args.build_dir / exe_name(role)).resolve(), args.frames, args.timing_log,
                                   args.save_sent, args.rate_hz, sender_source if role == "sender" else None, args.generate)
                       for c in channels] for role in roles}
    plans = {role: plan_for(args, channels, role, commands[role]) for role in roles}
    if args.dry_run:
        print(json.dumps(plans[roles[0]] if len(roles) == 1 else plans, indent=2))
        return 0
    for role in roles:
        executable = (args.build_dir / exe_name(role)).resolve()
        if (role == "receiver" or any(not c.is_board for c in channels)) and not executable.is_file():
            raise FileNotFoundError(f"missing executable: {executable}")
    if "sender" in roles and sender_source is not None:
        missing = [str(source_file(sender_source, c)) for c in channels
                   if not c.is_board and not source_file(sender_source, c).is_file()]
        if missing:
            raise FileNotFoundError("missing source files (run --role prepare first): " + ", ".join(missing))

    runs: dict[str, Running] = {}
    results: dict[str, list[dict[str, object]]] = {}
    return_code = 1
    launch_error: str | None = None

    def stop_all() -> None:
        stop_processes([p for run in runs.values() for p in run.processes])

    def stop_handler(_signum: int, _frame: object) -> None:
        stop_all()
        raise KeyboardInterrupt

    previous_sigterm = signal.signal(signal.SIGTERM, stop_handler)
    try:
        for role in roles:
            start_role(args, channels, role, commands[role], runs)
            if role == "receiver":
                wait_receivers_ready(runs[role].workdirs, runs[role].processes, announce=len(roles) == 1)
        if "sender" in runs:
            results["sender"] = wait_run(runs["sender"], channels, None)
        if "receiver" in runs:
            results["receiver"] = wait_run(runs["receiver"], channels, RECEIVER_GRACE_S if "sender" in runs else None)
        return_code = 0 if all(r["exit"] == 0 for rs in results.values() for r in rs) else 1
    except KeyboardInterrupt:
        stop_all()
        return_code = 130
    except OSError as exc:
        stop_all()
        launch_error = str(exc)
        return_code = 2
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        for run in runs.values():
            for handle in run.handles:
                handle.close()
            summary = {
                **plans[run.role],
                "status": "passed" if return_code == 0 else "interrupted" if return_code == 130 else "failed",
                "results": results.get(run.role, []),
            }
            if launch_error is not None:
                summary["error"] = launch_error
            (run.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    if launch_error is not None:
        print(f"multi-host launch failed: {launch_error}", file=sys.stderr)
    if len(roles) == 1 and roles[0] in runs:
        print((runs[roles[0]].output / "summary.json").read_text(encoding="utf-8"))
    else:
        for role, role_results in results.items():
            print(f"{role}: {sum(r['exit'] == 0 for r in role_results)}/{len(role_results)} module(s) exited 0")
    return return_code


def main() -> int:
    args = parse_args()
    if args.frames <= 0:
        raise ValueError("--frames must be positive")

    if not 1 <= args.rate_hz <= 1000:
        raise ValueError("--rate-hz must be in 1..1000")

    modules = parse_module_list(args.modules) if args.modules else None
    channels = select_channels(load_channels(args.config, args.expect_modules), args.only, modules)
    source_dir = args.source_dir.resolve() if args.source_dir else None
    if args.role == "prepare":
        return prepare(args, channels)
    if args.role == "report":
        return report(args, channels)
    if args.role == "check":
        return check(args, channels)
    if args.role == "deploy":
        return deploy(args, channels)
    if args.role == "run":
        if source_dir is None:
            raise ValueError("--role run requires --source-dir (source files are generated there and compared against)")
        if args.dry_run:
            prepare(args, channels)
            return run_roles(args, channels, ["receiver", "sender"], source_dir)
        if prepare(args, channels) != 0:
            return 1
        return_code = run_roles(args, channels, ["receiver", "sender"], source_dir)
        if return_code in (2, 130):
            return return_code
        report_code = report(args, channels)
        return return_code or report_code
    return run_roles(args, channels, [args.role], source_dir if args.role == "sender" else None)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(f"multi-host launch failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
