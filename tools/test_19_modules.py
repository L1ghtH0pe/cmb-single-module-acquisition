#!/usr/bin/env python3
"""CTest: rehearse the 19-module flow on localhost with run_multi_host.py --role run.

usage: test_19_modules.py <build_dir>

Builds a 19-module config on free localhost ports, then checks that
  - prepare + 19 receivers + 19 senders + report passes with source replay and with --generate,
  - a single flipped bit in one module's capture makes report fail for exactly that module,
  - --only boards fails cleanly when the config has no Zynq board.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "run_multi_host.py"
FRAME_BYTES = 4 + 44 + 1704 * 4 + 4
PAYLOAD_OFFSET = 4 + 44
FRAMES = 100
MODULES = 19


def free_ports(count: int) -> list[int]:
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def runner(build: Path, config: Path, *extra: str, role: str = "run") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RUNNER), "--role", role, "--config", str(config), "--expect-modules", str(MODULES),
         "--frames", str(FRAMES), "--build-dir", str(build), *extra],
        capture_output=True, text=True, timeout=180)


def main() -> int:
    build = Path(sys.argv[1]).resolve()
    work = Path(tempfile.mkdtemp(prefix="cmb-19-modules-"))
    try:
        config = work / "localhost-19.conf"
        ports = free_ports(MODULES)
        config.write_text("".join(f"{i} lo lo 127.0.0.1 127.0.0.1 {port} - -\n" for i, port in enumerate(ports)))

        replay = runner(build, config, "--source-dir", str(work / "src"), "--output", str(work / "out-replay"))
        assert replay.returncode == 0, replay.stdout + replay.stderr
        assert "结论：通过" in replay.stdout and f"发出 {MODULES * FRAMES} 帧，接收 {MODULES * FRAMES} 帧" in replay.stdout, replay.stdout
        assert (work / "out-replay" / "report.csv").is_file() and (work / "out-replay" / "report.md").is_file()

        generated = runner(build, config, "--generate", "--source-dir", str(work / "src-gen"), "--output", str(work / "out-generate"))
        assert generated.returncode == 0, generated.stdout + generated.stderr
        assert "结论：通过" in generated.stdout, generated.stdout

        # Flip one bit of module 7's capture: the report must name that module and nothing else.
        segment = next((work / "out-generate" / "receiver" / "module-007" / "captures" / "raw").glob("segment-*.bin"))
        data = bytearray(segment.read_bytes())
        data[50 * FRAME_BYTES + PAYLOAD_OFFSET + 4 * 100] ^= 0x04
        segment.write_bytes(bytes(data))
        bad = runner(build, config, "--source-dir", str(work / "src-gen"), "--output", str(work / "out-generate"), role="report")
        assert bad.returncode == 1, bad.stdout + bad.stderr
        failing = [line for line in bad.stdout.splitlines() if line.startswith("|") and "不符合" in line]
        assert len(failing) == 1 and failing[0].startswith("| 7 |") and "bit_errors" in failing[0], bad.stdout
        assert "结论：不通过" in bad.stdout and "误码 1 比特" in bad.stdout, bad.stdout

        none = runner(build, config, "--only", "boards", "--source-dir", str(work / "src"), "--output", str(work / "out-none"))
        assert none.returncode == 2 and "no module left" in none.stderr, none.stdout + none.stderr

        print("19-module rehearsal tests passed")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
