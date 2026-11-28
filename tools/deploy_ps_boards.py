#!/usr/bin/env python3
"""Deploy and run the CMB sender on real Zynq MPSoC PS-side boards over SSH.

Each board is a physical host reached over its own electrical-to-optical +
fiber link, not a local process or network namespace like run_multi_host.py
uses for simulated modules. Roles:

  check     SSH into every board and report reachability + sender presence
  deploy    copy the cross-compiled aarch64 sender binary to every board
  receiver  control host: start one local receiver per board, all listening
  sender    SSH into every board and run its sender, connecting back to the
            receiver(s) (started separately, or via --role receiver above)
  soak      control host: run receiver + sender together end to end and
            summarize each board's receiver-metrics.csv (frame loss, CRC
            errors, deadline misses) into one report
"""
from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

DEFAULT_RATE_HZ = 200
SSH_OPTS = ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]


@dataclass(frozen=True)
class Board:
    module_id: int
    ssh_host: str
    ssh_user: str
    board_ip: str
    rx_ip: str
    port: int
    remote_sender_path: str


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def parse_config(path: Path) -> list[Board]:
    boards: list[Board] = []
    seen_ids: set[int] = set()
    seen_ports: set[int] = set()
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 7:
            raise ValueError(f"{path}:{line_number}: expected 7 fields, got {len(fields)}")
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
        for label, value in (("board_ip", fields[3]), ("rx_ip", fields[4])):
            try:
                ipaddress.IPv4Address(value)
            except ipaddress.AddressValueError as exc:
                raise ValueError(f"{path}:{line_number}: invalid {label} {value!r}") from exc
        seen_ids.add(module_id)
        seen_ports.add(port)
        boards.append(Board(
            module_id=module_id,
            ssh_host=fields[1],
            ssh_user=fields[2],
            board_ip=fields[3],
            rx_ip=fields[4],
            port=port,
            remote_sender_path=fields[6],
        ))
    if not boards:
        raise ValueError(f"{path}: no boards configured")
    return boards


def ssh_target(board: Board) -> str:
    return f"{board.ssh_user}@{board.ssh_host}"


def run_parallel(jobs: list, workers: int) -> list:
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as pool:
        return list(pool.map(lambda job: job(), jobs))


def reject_if_output_exists(output: Path, boards: list[Board]) -> None:
    existing = [output / f"module-{b.module_id:03d}" for b in boards if (output / f"module-{b.module_id:03d}").exists()]
    if existing:
        raise OSError(f"{existing[0]} already exists; use a new --output so earlier results are not overwritten")


def deploy(args: argparse.Namespace, boards: list[Board]) -> int:
    """scp the cross-compiled sender binary to every board's remote_sender_path."""
    binary = args.binary.resolve()
    if not binary.is_file():
        raise FileNotFoundError(f"missing cross-compiled binary: {binary}")

    def copy_one(board: Board) -> subprocess.CompletedProcess[str]:
        command = ["scp", *SSH_OPTS, str(binary), f"{ssh_target(board)}:{board.remote_sender_path}"]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode == 0:
            subprocess.run(["ssh", *SSH_OPTS, ssh_target(board), f"chmod +x {shlex.quote(board.remote_sender_path)}"],
                            capture_output=True, text=True)
        return result

    if args.dry_run:
        for board in boards:
            print(f"scp {binary} -> {ssh_target(board)}:{board.remote_sender_path}")
        return 0

    print(f"deploying {binary} to {len(boards)} board(s)", flush=True)
    results = run_parallel([lambda b=b: copy_one(b) for b in boards], len(boards))
    failed = [(b, r) for b, r in zip(boards, results) if r.returncode != 0]
    for board, result in failed:
        print(f"deploy failed for module {board.module_id} ({ssh_target(board)}): {result.stderr}", file=sys.stderr)
    print(f"deployed {len(boards) - len(failed)}/{len(boards)} boards")
    return 0 if not failed else 1


def receiver_command(board: Board, executable: Path, frames: int, rate_hz: int, timing_log: bool) -> list[str]:
    command = [str(executable), str(board.port), str(frames), board.rx_ip,
               "--module-id", str(board.module_id), "--rate-hz", str(rate_hz)]
    if timing_log:
        command.extend(["--timing-log", "logs/timing.csv"])
    return command


def wait_receivers_ready(workdirs: list[Path], processes: list[subprocess.Popen[str]], timeout_s: float = 15.0) -> None:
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


def receiver(args: argparse.Namespace, boards: list[Board]) -> int:
    """Start one local receiver per board; block until every one finishes or is killed."""
    executable = (args.build_dir / "receiver").resolve()
    commands = [receiver_command(board, executable, args.frames, args.rate_hz, args.timing_log) for board in boards]
    if args.dry_run:
        for board, command in zip(boards, commands):
            print(f"module {board.module_id}: {shlex.join(command)}")
        return 0
    if not executable.is_file():
        raise FileNotFoundError(f"missing executable: {executable}")

    output = args.output.resolve()
    reject_if_output_exists(output, boards)
    processes: list[subprocess.Popen[str]] = []
    handles = []
    workdirs = []
    for board, command in zip(boards, commands):
        workdir = output / f"module-{board.module_id:03d}"
        (workdir / "logs").mkdir(parents=True, exist_ok=True)
        workdirs.append(workdir)
        stdout = (workdir / "receiver.stdout.log").open("w", encoding="utf-8")
        stderr = (workdir / "receiver.stderr.log").open("w", encoding="utf-8")
        handles.extend((stdout, stderr))
        processes.append(subprocess.Popen(command, cwd=workdir, stdout=stdout, stderr=stderr, text=True))
    try:
        wait_receivers_ready(workdirs, processes)
        print(f"ready: {len(boards)} receivers listening; start --role sender now", flush=True)
        for process in processes:
            process.wait()
    finally:
        for handle in handles:
            handle.close()
    return 0 if all(p.returncode == 0 for p in processes) else 1


def sender_command(board: Board, frames: int, rate_hz: int, timing_log: bool) -> list[str]:
    remote = [board.remote_sender_path, board.rx_ip, str(board.port), str(frames),
              "--module-id", str(board.module_id), "--bind-host", board.board_ip, "--rate-hz", str(rate_hz)]
    if timing_log:
        remote.extend(["--timing-log", f"/tmp/cmb-sender-m{board.module_id:03d}-timing.csv"])
    return ["ssh", *SSH_OPTS, ssh_target(board), shlex.join(remote)]


def sender(args: argparse.Namespace, boards: list[Board]) -> int:
    """SSH into every board and run its sender; blocks until all finish."""
    commands = [sender_command(board, args.frames, args.rate_hz, args.timing_log) for board in boards]
    plan = {
        "role": "sender",
        "frames": args.frames,
        "rate_hz": args.rate_hz,
        "config": str(args.config.resolve()),
        "boards": [{**asdict(board), "command": shlex.join(cmd)} for board, cmd in zip(boards, commands)],
    }
    if args.dry_run:
        print(json.dumps(plan, indent=2))
        return 0

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    print(f"starting sender on {len(boards)} board(s): frames={args.frames} rate_hz={args.rate_hz}", flush=True)

    def run_one(board: Board, command: list[str]) -> dict[str, object]:
        workdir = output / f"module-{board.module_id:03d}"
        workdir.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        result = subprocess.run(command, capture_output=True, text=True)
        (workdir / "sender.stdout.log").write_text(result.stdout, encoding="utf-8")
        (workdir / "sender.stderr.log").write_text(result.stderr, encoding="utf-8")
        return {
            "module_id": board.module_id,
            "ssh_host": board.ssh_host,
            "exit": result.returncode,
            "duration_s": round(time.monotonic() - start, 3),
            "status": "passed" if result.returncode == 0 else "failed",
        }

    results = run_parallel([lambda b=b, c=c: run_one(b, c) for b, c in zip(boards, commands)], len(boards))
    for result in results:
        print(json.dumps(result))
    (output / "summary.json").write_text(json.dumps({**plan, "results": results}, indent=2) + "\n", encoding="utf-8")
    return 0 if all(r["exit"] == 0 for r in results) else 1


def check(args: argparse.Namespace, boards: list[Board]) -> int:
    """SSH into every board and report reachability + sender binary presence."""
    def check_one(board: Board) -> dict[str, object]:
        ping = subprocess.run(["ping", "-c", "2", "-W", "2", board.ssh_host], capture_output=True, text=True)
        ssh_ok = subprocess.run(["ssh", *SSH_OPTS, ssh_target(board), "echo ok"], capture_output=True, text=True)
        binary_ok = subprocess.run(["ssh", *SSH_OPTS, ssh_target(board), f"test -x {shlex.quote(board.remote_sender_path)}"],
                                    capture_output=True, text=True)
        return {
            "module_id": board.module_id,
            "ssh_host": board.ssh_host,
            "ping_ok": ping.returncode == 0,
            "ssh_ok": ssh_ok.returncode == 0 and ssh_ok.stdout.strip() == "ok",
            "sender_present": binary_ok.returncode == 0,
        }

    results = run_parallel([lambda b=b: check_one(b) for b in boards], len(boards))
    for result in results:
        ok = result["ping_ok"] and result["ssh_ok"] and result["sender_present"]
        print(f"module {result['module_id']:3d} ({result['ssh_host']}): "
              f"ping={'ok' if result['ping_ok'] else 'FAIL'} "
              f"ssh={'ok' if result['ssh_ok'] else 'FAIL'} "
              f"sender={'present' if result['sender_present'] else 'MISSING'} "
              f"-> {'OK' if ok else 'NOT READY'}")
    return 0 if all(r["ping_ok"] and r["ssh_ok"] and r["sender_present"] for r in results) else 1


def last_metrics_row(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    return rows[-1] if rows else {}


def soak(args: argparse.Namespace, boards: list[Board]) -> int:
    """Run receiver (local) + sender (SSH) together, then summarize each board's metrics."""
    receiver_exe = (args.build_dir / "receiver").resolve()
    if not receiver_exe.is_file():
        raise FileNotFoundError(f"missing executable: {receiver_exe}")

    output = args.output.resolve()
    receiver_commands = [receiver_command(board, receiver_exe, args.frames, args.rate_hz, True) for board in boards]
    sender_commands = [sender_command(board, args.frames, args.rate_hz, False) for board in boards]
    if args.dry_run:
        for board, rc, sc in zip(boards, receiver_commands, sender_commands):
            print(f"module {board.module_id}: receiver: {shlex.join(rc)}")
            print(f"module {board.module_id}: sender:   {shlex.join(sc)}")
        return 0
    reject_if_output_exists(output, boards)

    processes: list[subprocess.Popen[str]] = []
    handles = []
    workdirs = []
    for board, command in zip(boards, receiver_commands):
        workdir = output / f"module-{board.module_id:03d}"
        (workdir / "logs").mkdir(parents=True, exist_ok=True)
        workdirs.append(workdir)
        stdout = (workdir / "receiver.stdout.log").open("w", encoding="utf-8")
        stderr = (workdir / "receiver.stderr.log").open("w", encoding="utf-8")
        handles.extend((stdout, stderr))
        processes.append(subprocess.Popen(command, cwd=workdir, stdout=stdout, stderr=stderr, text=True))

    try:
        wait_receivers_ready(workdirs, processes)
        print(f"receivers ready, starting sender on {len(boards)} board(s)", flush=True)

        def run_sender(board: Board, command: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(command, capture_output=True, text=True)

        sender_results = run_parallel(
            [lambda b=b, c=c: run_sender(b, c) for b, c in zip(boards, sender_commands)], len(boards))
        for process in processes:
            process.wait(timeout=30)
    finally:
        stop_remaining = [p for p in processes if p.poll() is None]
        for process in stop_remaining:
            process.terminate()
        for process in stop_remaining:
            process.wait(timeout=5)
        for handle in handles:
            handle.close()

    rows = []
    for board, workdir, sender_result, receiver_process in zip(boards, workdirs, sender_results, processes):
        metrics = last_metrics_row(workdir / "logs" / "receiver-metrics.csv")
        frame_count = int(metrics.get("frame_count") or 0)
        checks = {
            "sender_exit": sender_result.returncode == 0,
            "receiver_exit": receiver_process.returncode == 0,
            "frame_count": frame_count == args.frames,
            "crc_errors": int(metrics.get("crc_error_count") or -1) == 0,
            "parse_failures": int(metrics.get("parse_fail_count") or -1) == 0,
            "tcp_disconnects": int(metrics.get("tcp_disconnect_count") or -1) == 0,
        }
        rows.append({
            "module_id": board.module_id,
            "frame_count": frame_count,
            "expected_frames": args.frames,
            "crc_error_count": metrics.get("crc_error_count", ""),
            "parse_fail_count": metrics.get("parse_fail_count", ""),
            "tcp_disconnect_count": metrics.get("tcp_disconnect_count", ""),
            "recv_gap_avg_us": metrics.get("recv_gap_avg_us", ""),
            "recv_gap_max_us": metrics.get("recv_gap_max_us", ""),
            "recv_deadline_miss_count": metrics.get("recv_deadline_miss_count", ""),
            "failed_checks": ",".join(k for k, ok in checks.items() if not ok),
            "pass": all(checks.values()),
        })

    for row in rows:
        status = "PASS" if row["pass"] else f"FAIL ({row['failed_checks']})"
        print(f"module {row['module_id']:3d}: frames={row['frame_count']}/{row['expected_frames']} "
              f"crc_err={row['crc_error_count']} deadline_miss={row['recv_deadline_miss_count']} "
              f"recv_gap_avg_us={row['recv_gap_avg_us']} recv_gap_max_us={row['recv_gap_max_us']} -> {status}")

    with (output / "soak-report.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    passed = all(row["pass"] for row in rows)
    print(f"soak {'PASSED' if passed else 'FAILED'}: {sum(r['pass'] for r in rows)}/{len(rows)} board(s) ok")
    return 0 if passed else 1


def parse_args() -> argparse.Namespace:
    root = project_root()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--role", choices=("check", "deploy", "receiver", "sender", "soak"), required=True)
    parser.add_argument("--config", type=Path, default=root / "configs" / "ps-boards.example.conf")
    parser.add_argument("--binary", type=Path, default=root / "build-aarch64" / "sender",
                        help="deploy: local cross-compiled aarch64 sender to copy to every board")
    parser.add_argument("--build-dir", type=Path, default=root / "build",
                        help="receiver/soak: directory containing the locally built receiver executable")
    parser.add_argument("--frames", type=int, default=1000, help="frames per board (12 h at 200 Hz: 8640000)")
    parser.add_argument("--rate-hz", type=int, default=DEFAULT_RATE_HZ)
    parser.add_argument("--timing-log", action="store_true", help="write per-frame timing CSV on each board under /tmp")
    parser.add_argument("--output", type=Path, default=Path("/tmp/cmb-ps-boards"))
    parser.add_argument("--dry-run", action="store_true", help="print planned actions without executing them")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.role in ("sender", "receiver", "soak") and (args.frames <= 0 or not 1 <= args.rate_hz <= 1000):
        raise ValueError("--frames must be positive and --rate-hz must be in 1..1000")
    boards = parse_config(args.config)
    if args.role == "deploy":
        return deploy(args, boards)
    if args.role == "check":
        return check(args, boards)
    if args.role == "receiver":
        return receiver(args, boards)
    if args.role == "soak":
        return soak(args, boards)
    return sender(args, boards)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, FileNotFoundError) as exc:
        print(f"deploy_ps_boards failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
