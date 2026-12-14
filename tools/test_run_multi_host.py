#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from run_multi_host import command_for, load_channels, parse_compare, parse_config, parse_module_list, select_channels


class MultiHostTests(unittest.TestCase):
    def write_config(self, text: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False)
        with handle:
            handle.write(text)
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        return Path(handle.name)

    def test_builds_commands_for_both_roles(self) -> None:
        path = self.write_config(
            "3 enp3s0 rx0 192.168.13.2 192.168.13.1 19003 tx-ns -\n"
        )
        channel = parse_config(path)[0]

        sender = command_for(channel, "sender", Path("/opt/cmb/sender"), 1000, True)
        self.assertEqual(sender[:4], ["ip", "netns", "exec", "tx-ns"])
        self.assertIn("--bind-host", sender)
        self.assertEqual(sender[sender.index("--bind-host") + 1], "192.168.13.2")
        self.assertIn("192.168.13.1", sender)
        self.assertIn("19003", sender)
        self.assertIn("--module-id", sender)

        receiver = command_for(channel, "receiver", Path("/opt/cmb/receiver"), 1000, False)
        self.assertEqual(receiver[0], "/opt/cmb/receiver")
        self.assertEqual(receiver[1:4], ["19003", "1000", "192.168.13.1"])
        self.assertEqual(receiver[4:8], ["--module-id", "3", "--rate-hz", "200"])

    def test_rate_and_source_are_passed_to_sender(self) -> None:
        path = self.write_config("4 a b 192.168.1.2 192.168.1.1 9004 - -\n")
        channel = parse_config(path)[0]
        sender = command_for(channel, "sender", Path("/opt/cmb/sender"), 10, False, False, 240, Path("/data/src"))
        self.assertEqual(sender[sender.index("--rate-hz") + 1], "240")
        self.assertEqual(sender[sender.index("--input") + 1], "/data/src/source-m004.bin")
        receiver = command_for(channel, "receiver", Path("/opt/cmb/receiver"), 10, False, False, 240, Path("/data/src"))
        self.assertNotIn("--input", receiver)
        self.assertEqual(receiver[receiver.index("--rate-hz") + 1], "240")

    def test_parse_compare_reads_summary(self) -> None:
        text = (
            "MISSING frame_id=5 (expected s.bin:5)\n"
            "frame_bytes=6868\n"
            "expected_frames=10 invalid=0 out_of_order=0 trailing_bytes=0\n"
            "actual_frames=9 invalid=1 out_of_order=0 trailing_bytes=0\n"
            "identical=8 mismatched=1 missing=1 unexpected=0\n"
            "compared_bits=985248 bit_errors=3 ber=3.045e-06 frame_loss_rate=1.000e-01\n"
            "result=DIFFERENT\n"
        )
        values = parse_compare(text)
        self.assertEqual(values["expected_frames"], "10")
        self.assertEqual(values["actual_frames"], "9")
        self.assertEqual(values["actual_invalid"], "1")
        self.assertEqual(values["missing"], "1")
        self.assertEqual(values["bit_errors"], "3")
        self.assertEqual(values["result"], "DIFFERENT")

    def test_sender_can_save_sent_frames(self) -> None:
        path = self.write_config("1 a b 192.168.1.2 192.168.1.1 9001 - -\n")
        channel = parse_config(path)[0]
        sender = command_for(channel, "sender", Path("/opt/cmb/sender"), 10, False, True)
        self.assertEqual(sender[-2:], ["--save-sent", "captures/sent"])
        receiver = command_for(channel, "receiver", Path("/opt/cmb/receiver"), 10, False, True)
        self.assertNotIn("--save-sent", receiver)

    def test_rejects_duplicate_ports(self) -> None:
        path = self.write_config(
            "0 a b 192.168.1.2 192.168.1.1 9000 - -\n"
            "1 c d 192.168.2.2 192.168.2.1 9000 - -\n"
        )
        with self.assertRaisesRegex(ValueError, "duplicate port"):
            parse_config(path)

    def test_rejects_invalid_ipv4_address(self) -> None:
        path = self.write_config("0 a b not-an-ip 192.168.1.1 9000 - -\n")
        with self.assertRaisesRegex(ValueError, "invalid tx_ip"):
            parse_config(path)

    BOARD_ROW = "0 192.168.1.102 petalinux 192.168.1.102 192.168.1.100 19000 /home/petalinux/sender\n"

    def test_board_row_runs_sender_over_ssh_and_generates_the_stream(self) -> None:
        board = parse_config(self.write_config(self.BOARD_ROW))[0]
        self.assertTrue(board.is_board)
        self.assertEqual(board.ssh_target, "petalinux@192.168.1.102")

        # A board has no source files, so a source dir still means: generate the same stream frame_gen wrote.
        sender = command_for(board, "sender", Path("/local/sender"), 100, False, False, 200, Path("/data/src"))
        self.assertEqual(sender[0], "ssh")
        self.assertEqual(sender[sender.index("petalinux@192.168.1.102") + 1][:21], "/home/petalinux/sende")
        remote = sender[-1]
        self.assertIn("--gen-pattern random --seed 1", remote)
        self.assertIn("--bind-host 192.168.1.102", remote)
        self.assertNotIn("--input", remote)
        self.assertNotIn("/local/sender", remote)

        receiver = command_for(board, "receiver", Path("/local/receiver"), 100, False)
        self.assertEqual(receiver[0], "/local/receiver")  # the receiver always runs locally
        self.assertEqual(receiver[1:4], ["19000", "100", "192.168.1.100"])

    def test_generate_replaces_input_for_simulated_modules(self) -> None:
        channel = parse_config(self.write_config("5 a b 192.168.1.2 192.168.1.1 9005 - -\n"))[0]
        generated = command_for(channel, "sender", Path("/opt/cmb/sender"), 10, False, generate=True)
        self.assertEqual(generated[generated.index("--gen-pattern") + 1], "random")
        self.assertEqual(generated[generated.index("--seed") + 1], "6")  # same seed prepare gives frame_gen
        self.assertNotIn("--input", generated)

    def test_configs_combine_and_stay_unique_across_files(self) -> None:
        sim = self.write_config("3 a b 192.168.1.2 192.168.1.1 19003 - -\n")
        boards = self.write_config(self.BOARD_ROW)
        channels = load_channels([sim, boards], expect_modules=2)
        self.assertEqual([c.module_id for c in channels], [0, 3])
        self.assertEqual([c.is_board for c in channels], [True, False])
        self.assertEqual([c.module_id for c in select_channels(channels, "boards")], [0])
        self.assertEqual([c.module_id for c in select_channels(channels, "sim")], [3])

        with self.assertRaisesRegex(ValueError, "expected 19 modules"):
            load_channels([sim, boards], expect_modules=19)
        clash = self.write_config("0 a b 192.168.1.2 192.168.1.1 19099 - -\n")
        with self.assertRaisesRegex(ValueError, "duplicate module_id 0"):
            load_channels([boards, clash])
        clash = self.write_config("9 a b 192.168.1.2 192.168.1.1 19000 - -\n")
        with self.assertRaisesRegex(ValueError, "duplicate port 19000"):
            load_channels([boards, clash])
        with self.assertRaisesRegex(ValueError, "no module left"):
            select_channels(load_channels([sim]), "boards")

    def test_repository_example_configs_form_the_19_module_allocation(self) -> None:
        root = Path(__file__).resolve().parents[1] / "configs"
        channels = load_channels([root / "sim-16.conf", root / "ps-boards.conf"], expect_modules=19)
        self.assertEqual([c.module_id for c in channels], list(range(19)))
        self.assertEqual([c.module_id for c in channels if c.is_board], [0, 1, 2])

    def test_rejects_wrong_field_count(self) -> None:
        with self.assertRaisesRegex(ValueError, "expected 8 fields"):
            parse_config(self.write_config("0 a b 192.168.1.2 192.168.1.1 9000\n"))

    def test_module_list_and_selection(self) -> None:
        self.assertEqual(parse_module_list("0,3-5, 9"), {0, 3, 4, 5, 9})
        with self.assertRaisesRegex(ValueError, "empty range"):
            parse_module_list("5-3")
        root = Path(__file__).resolve().parents[1] / "configs"
        channels = load_channels([root / "sim-16.conf", root / "ps-boards.conf"], expect_modules=19)
        self.assertEqual([c.module_id for c in select_channels(channels, "all", {0, 3, 4})], [0, 3, 4])
        self.assertEqual([c.module_id for c in select_channels(channels, "boards", {0, 3})], [0])
        with self.assertRaisesRegex(ValueError, "not in the config files: \\[99\\]"):
            select_channels(channels, "all", {99})
        with self.assertRaisesRegex(ValueError, "no module left"):
            select_channels(channels, "boards", {3})

    def test_site_plan_addressing_is_consistent(self) -> None:
        root = Path(__file__).resolve().parents[1] / "configs"
        channels = load_channels([root / "sim-16.conf", root / "ps-boards.conf"], expect_modules=19)
        self.assertEqual({c.rx_ip for c in channels}, {"192.168.1.10"})
        self.assertEqual([c.port for c in channels], [19000 + c.module_id for c in channels])
        self.assertEqual(len({c.tx_ip for c in channels}), 19)  # no two modules share a source address
        for channel in channels:
            if not channel.is_board:
                self.assertEqual(channel.tx_ip, f"192.168.1.{200 + channel.module_id}")


if __name__ == "__main__":
    unittest.main()
