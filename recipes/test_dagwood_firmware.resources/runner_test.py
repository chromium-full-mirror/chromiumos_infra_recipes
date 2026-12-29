#!/usr/bin/env vpython3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for test_dagwood_firmware.resources/runner.py."""

import argparse
import base64
from datetime import datetime
from datetime import timezone
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock
import urllib.error

import runner


def _make_args(**overrides):
  defaults = {
      "platform": ["it8xxx2/it82002aw"],
      "test_path": [],
      "test_scenario": [],
      "extra_args": ["--sram"],
      "skip_update": False,
      "skip_dagwood_firmware_update": False,
      "manifest_commit": "",
      "builder_name": "ec-dagwood-ite-nightly",
      "output_json": "",
      "host": "192.168.231.1",
      "port": 2376,
  }
  defaults.update(overrides)
  return argparse.Namespace(**defaults)


class RunnerTest(unittest.TestCase):
  """Tests for multi-board Dagwood runner helpers and ResultDB tags."""

  def test_resolve_board_id_from_skylab_dut_id_prefixed(self):
    with mock.patch.dict(
        "os.environ",
        {"SKYLAB_DUT_ID": "  dagwood-36353831343251190031004d \n"},
        clear=True,
    ):
      self.assertEqual(runner.resolve_board_id(), "36353831343251190031004D")

  def test_resolve_board_id_from_bare_serial(self):
    with mock.patch.dict(
        "os.environ",
        {"SKYLAB_DUT_ID": "36353831343251190032001A"},
        clear=True,
    ):
      self.assertEqual(runner.resolve_board_id(), "36353831343251190032001A")

  def test_resolve_board_id_rejects_missing_or_invalid_dut_id(self):
    with mock.patch.dict("os.environ", {"SKYLAB_DUT_ID": "DAGWOOD_AIC_01"},
                         clear=True):
      with self.assertRaises(ValueError):
        runner.resolve_board_id()
    with mock.patch.dict("os.environ", {}, clear=True):
      with self.assertRaises(ValueError):
        runner.resolve_board_id()

  def test_resolve_workspace_host_dir_isolates_per_bot(self):
    with mock.patch.dict(
        "os.environ",
        {"SWARMING_BOT_ID": "crossk-satlab-example-dagwood-1"},
        clear=True,
    ):
      self.assertEqual(
          runner.resolve_workspace_host_dir("36353831343251190031004D"),
          "/usr/local/ec-workspaces/satlab-example-dagwood-1",
      )
    with mock.patch.dict("os.environ", {}, clear=True):
      self.assertEqual(
          runner.resolve_workspace_host_dir("36353831343251190031004D"),
          "/usr/local/ec-workspaces/dagwood-36353831343251190031004D",
      )

  def test_construct_test_cmd_includes_board_id(self):
    args = _make_args()
    cmd = runner.construct_test_cmd(args, "36353831343251190031004D")
    self.assertIn(
        "./build_from_chroot.py -f --flasher dfu "
        "--board-id 36353831343251190031004D",
        cmd,
    )
    self.assertIn(
        "./dagwood --board-id 36353831343251190031004D "
        "-p it8xxx2/it82002aw --sram",
        cmd,
    )

  @mock.patch("runner.http.client.HTTPSConnection")
  def test_run_docker_container_mounts_isolated_workspace_and_shm(
      self, mock_https_cls):
    conn = mock.MagicMock()
    mock_https_cls.return_value = conn

    def make_resp(status=200, body=b""):
      resp = mock.MagicMock()
      resp.status = status
      stream = io.BytesIO(body)
      resp.read.side_effect = stream.read
      return resp

    conn.getresponse.side_effect = [
        make_resp(200,
                  json.dumps({
                      "Id": "abcdef1234567890"
                  }).encode("utf-8")),
        make_resp(204, b""),
        make_resp(200, b""),
        make_resp(200,
                  json.dumps({
                      "StatusCode": 0
                  }).encode("utf-8")),
        make_resp(404, b""),
        make_resp(404, b""),
        make_resp(404, b""),
        make_resp(204, b""),
    ]

    args = _make_args()
    with mock.patch.dict(
        "os.environ",
        {"SWARMING_BOT_ID": "crossk-satlab-example-dagwood-2"},
        clear=True,
    ):
      cid, exit_code, _ = runner.run_docker_container(
          args,
          mock.Mock(),
          "36353831343251190032001A",
      )

    self.assertEqual(cid, "abcdef1234567890")
    self.assertEqual(exit_code, 0)
    create_call = conn.request.call_args_list[0]
    self.assertEqual(create_call.args[:2], ("POST", "/containers/create"))
    payload = json.loads(create_call.kwargs["body"])
    self.assertNotIn("Env", payload)
    self.assertEqual(payload["Cmd"][:2], ["bash", "-c"])
    self.assertEqual(
        payload["HostConfig"]["Binds"],
        [
            "/usr/local/ec-workspaces/satlab-example-dagwood-2:/workspace",
            "/dev:/dev",
            "/dev/shm:/dev/shm",
            "/run/udev:/run/udev:ro",
        ],
    )

  def test_report_results_to_resultdb_uses_builder_name(self):
    twister_payload = {
        "testsuites": [{
            "name":
                "aic.i2c",
            "platform":
                "npcx9/npcx9m7f",
            "testcases": [{
                "identifier": "aic.i2c.test_basic",
                "execution_time": "1.25",
                "status": "passed",
            }],
        }]
    }
    captured = {}

    def fake_urlopen(req, **_kwargs):
      captured["body"] = json.loads(req.data.decode("utf-8"))
      resp = mock.MagicMock()
      resp.read.return_value = b"{}"
      resp.__enter__.return_value = resp
      return resp

    with mock.patch("runner.os.path.exists", return_value=True), \
         mock.patch(
             "builtins.open",
             mock.mock_open(
                 read_data=json.dumps({
                     "result_sink": {
                         "address": "127.0.0.1:12345",
                         "auth_token": "tok",
                     }
                 })),
         ), \
         mock.patch("runner.urllib.request.urlopen", side_effect=fake_urlopen), \
         mock.patch.dict(
             "os.environ",
             {
                 "LUCI_CONTEXT": "/tmp/fake_luci_ctx.json",
                 "SWARMING_BOT_ID": "crossk-satlab-example-dagwood-3",
             },
             clear=True,
         ):
      stats = runner.report_results_to_resultdb(
          json.dumps(twister_payload).encode("utf-8"),
          start_time="2026-11-20T07:00:00.000000Z",
          builder_name="ec-dagwood-npcx-nightly",
      )

    self.assertEqual(stats["passed"], 1)
    tr = captured["body"]["testResults"][0]
    self.assertEqual(tr["testId"], "aic.i2c.test_basic")
    tags = {t["key"]: t["value"] for t in tr["tags"]}
    self.assertEqual(tags["platform"], "npcx9/npcx9m7f")
    self.assertEqual(tags["model"], "npcx9/npcx9m7f")
    self.assertEqual(tags["image"], "dagwood-release-main/npcx9.npcx9m7f")
    self.assertEqual(tags["job_name"], "ec-dagwood-npcx-nightly")
    self.assertEqual(tags["buildbucket_builder"], "ec-dagwood-npcx-nightly")
    self.assertEqual(tags["hostname"], "crossk-satlab-example-dagwood-3")

  def test_report_results_skips_none_cases_only_when_suite_passed(self):
    passed_suite_payload = {
        "testsuites": [{
            "name":
                "aic.i2c",
            "platform":
                "realtek/rts5912",
            "status":
                "passed",
            "testcases": [
                {
                    "identifier": "aic.i2c.aic_i2c.i2c_read_write",
                    "execution_time": "0.00",
                    "status": "None",
                },
                {
                    "identifier": "aic.i2c.aic_i2c.i2c_clock_stretch_50ms",
                    "execution_time": "0.00",
                    "status": None,
                },
                {
                    "identifier": "aic.i2c.i2c_read_write",
                    "execution_time": "0.42",
                    "status": "passed",
                },
                {
                    "identifier": "aic.i2c.i2c_clock_stretch_50ms",
                    "execution_time": "0.31",
                    "status": "passed",
                },
            ],
        }]
    }
    failed_suite_payload = {
        "testsuites": [{
            "name":
                "aic.i2c",
            "platform":
                "realtek/rts5912",
            "status":
                "failed",
            "testcases": [{
                "identifier": "aic.i2c.aic_i2c.i2c_read_write",
                "execution_time": "0.00",
                "status": "None",
            },],
        }]
    }
    with mock.patch.dict("os.environ", {}, clear=True):
      passed_stats = runner.report_results_to_resultdb(
          json.dumps(passed_suite_payload).encode("utf-8"))
      failed_stats = runner.report_results_to_resultdb(
          json.dumps(failed_suite_payload).encode("utf-8"))

    self.assertEqual(
        passed_stats,
        {
            "passed": 2,
            "failed": 0,
            "skipped": 0,
            "total": 2
        },
    )
    self.assertEqual(
        failed_stats,
        {
            "passed": 0,
            "failed": 1,
            "skipped": 0,
            "total": 1
        },
    )

  def test_main_fails_when_docker_tls_certs_missing(self):
    with tempfile.TemporaryDirectory() as tmpdir:
      out_json = os.path.join(tmpdir, "out.json")
      args = _make_args(output_json=out_json)
      with mock.patch("runner.parse_args", return_value=args), \
           mock.patch("runner.get_docker_ssl_context", return_value=None), \
           mock.patch("runner.fetch_manifest_snapshot") as mock_fetch, \
           mock.patch("runner.run_docker_container") as mock_docker:
        with self.assertRaises(SystemExit) as cm:
          runner.main()

      self.assertEqual(cm.exception.code, 1)
      mock_fetch.assert_not_called()
      mock_docker.assert_not_called()
      with open(out_json, "r", encoding="utf-8") as f:
        stats = json.load(f)
      self.assertEqual(
          stats,
          {
              "passed": 0,
              "failed": 0,
              "skipped": 0,
              "total": 0,
              "exit_code": 1,
          },
      )

  def test_build_summary_html_truncates_large_log_within_limit(self):
    # Include HTML-escapable characters and multi-byte UTF-8 runes.
    body = ("<line & \"quote\" \u2192 ok>\n" * 400) + "E Failed: KSI7 mismatch"
    summary = runner.build_summary_html("failed", 1.5, "", body)
    self.assertLessEqual(
        len(summary.encode("utf-8")), runner.MAX_SUMMARY_HTML_BYTES)
    self.assertTrue(summary.startswith("<pre>... (truncated)\n"))
    self.assertTrue(summary.endswith("E Failed: KSI7 mismatch</pre>"))

  def test_build_summary_html_truncates_large_reason_and_log(self):
    reason = "R&D failure reason " * 400
    log_text = "trace line <foo>\n" * 400
    summary = runner.build_summary_html("failed", 2.0, reason, log_text)
    self.assertLessEqual(
        len(summary.encode("utf-8")), runner.MAX_SUMMARY_HTML_BYTES)
    self.assertIn("<b>Reason:</b> ", summary)
    self.assertTrue(summary.endswith("</pre>"))

  def test_truncate_utf8_bytes_respects_multibyte_boundary(self):
    # Each "\u2192" (arrow) is 3 UTF-8 bytes; 400 chars = 1200 bytes > 1024.
    msg = "\u2192" * 400
    truncated = runner.truncate_utf8_bytes(msg)
    encoded = truncated.encode("utf-8")
    self.assertLessEqual(len(encoded), runner.MAX_PRIMARY_ERROR_BYTES)
    self.assertEqual(len(encoded), 1023)
    self.assertEqual(truncated, "\u2192" * 341)

  def test_sanitize_duration_clamps_bogus_and_invalid_values(self):
    start_dt = datetime(2026, 12, 14, 7, 0, 0, tzinfo=timezone.utc)
    now_dt = datetime(2026, 12, 14, 7, 12, 0, tzinfo=timezone.utc)
    self.assertEqual(
        runner.sanitize_duration("4097.117", "tickless", start_dt, now_dt),
        720.0,
    )
    self.assertEqual(
        runner.sanitize_duration("0.867", "tickless", start_dt, now_dt),
        0.867,
    )
    self.assertEqual(
        runner.sanitize_duration("-5.0", "neg", start_dt, now_dt),
        0.0,
    )
    self.assertEqual(
        runner.sanitize_duration("nan", "nan_case", start_dt, now_dt),
        0.0,
    )
    self.assertEqual(
        runner.sanitize_duration("inf", "inf_case", start_dt, now_dt),
        0.0,
    )
    self.assertEqual(
        runner.sanitize_duration(10**400, "overflow", start_dt, now_dt),
        0.0,
    )
    self.assertEqual(
        runner.sanitize_duration("9999.0", "no_start", None, now_dt),
        runner.DEFAULT_MAX_DURATION_SECS,
    )

  def test_report_results_retries_individually_on_http_400(self):
    twister_payload = {
        "testsuites": [{
            "name":
                "aic.i2c",
            "platform":
                "npcx9/npcx9m7f",
            "testcases": [
                {
                    "identifier": "aic.i2c.bad_case",
                    "execution_time": "1.0",
                    "status": "failed",
                },
                {
                    "identifier": "aic.i2c.good_case",
                    "execution_time": "1.0",
                    "status": "passed",
                },
            ],
        }]
    }
    posted_ids = []

    def fake_urlopen(req, **_kwargs):
      body = json.loads(req.data.decode("utf-8"))
      ids = [tr["testId"] for tr in body["testResults"]]
      if "aic.i2c.bad_case" in ids:
        raise urllib.error.HTTPError(
            req.full_url,
            400,
            "Bad Request",
            {},
            io.BytesIO(b"invalid test result"),
        )
      posted_ids.extend(ids)
      resp = mock.MagicMock()
      resp.read.return_value = b"{}"
      resp.__enter__.return_value = resp
      return resp

    with mock.patch("runner.os.path.exists", return_value=True), \
         mock.patch(
             "builtins.open",
             mock.mock_open(
                 read_data=json.dumps({
                     "result_sink": {
                         "address": "127.0.0.1:12345",
                         "auth_token": "tok",
                     }
                 })),
         ), \
         mock.patch("runner.urllib.request.urlopen", side_effect=fake_urlopen), \
         mock.patch.dict(
             "os.environ",
             {"LUCI_CONTEXT": "/tmp/fake_luci_ctx.json"},
             clear=True,
         ):
      stats = runner.report_results_to_resultdb(
          json.dumps(twister_payload).encode("utf-8"),
          start_time="2026-11-20T07:00:00.000000Z",
      )

    self.assertEqual(stats["total"], 2)
    self.assertEqual(posted_ids, ["aic.i2c.good_case"])

  def test_construct_test_cmd_cleans_stale_twister_json(self):
    args = _make_args()
    cmd = runner.construct_test_cmd(args, "36353831343251190031004D")
    self.assertTrue(
        cmd.startswith(
            "rm -f /workspace/src/platform/ec/twister-out/twister.json "
            "/workspace/twister-out/twister.json "
            "/workspace/src/platform/ec/twister-out-flash/twister.json && "))

  def test_construct_test_cmd_adds_flash_pass_only_for_sram(self):
    sram_cmd = runner.construct_test_cmd(
        _make_args(extra_args=["--sram", "-x=CONFIG_FOO=1"]),
        "36353831343251190031004D",
    )
    self.assertIn(
        "./dagwood --board-id 36353831343251190031004D "
        "-p it8xxx2/it82002aw --sram -x=CONFIG_FOO=1 -e flash_required; "
        "sram_rc=$?; "
        "./dagwood --board-id 36353831343251190031004D "
        "-p it8xxx2/it82002aw -x=CONFIG_FOO=1 -t flash_required "
        "-O /workspace/src/platform/ec/twister-out-flash; flash_rc=$?; "
        "if [ $sram_rc -ne 0 ]; then exit $sram_rc; fi; exit $flash_rc)",
        sram_cmd,
    )

    short_cmd = runner.construct_test_cmd(
        _make_args(extra_args=[
            "-r",
            "-b",
            "-v",
            "-n",
            "-c",
            "--no-shadow",
            "--no-upload-cros-rdb",
            "--retry-failed",
            "1",
            "-e",
            "slow",
            "--extra-args",
            "CONFIG_BAR=y",
        ]),
        "36353831343251190031004D",
    )
    self.assertIn(
        "-p it8xxx2/it82002aw -b -v -n -c --no-shadow --no-upload-cros-rdb "
        "--retry-failed 1 -e slow --extra-args CONFIG_BAR=y -t flash_required "
        "-O /workspace/src/platform/ec/twister-out-flash",
        short_cmd,
    )

    bare_short_cmd = runner.construct_test_cmd(
        _make_args(extra_args=["-r"]),
        "36353831343251190031004D",
    )
    self.assertIn("-r -e flash_required;", bare_short_cmd)
    self.assertIn("-t flash_required", bare_short_cmd)

    flash_cmd = runner.construct_test_cmd(
        _make_args(extra_args=[]),
        "36353831343251190031004D",
    )
    self.assertNotIn("flash_required", flash_cmd)
    self.assertNotIn("twister-out-flash", flash_cmd)

    for tag_args in (
        ["--sram", "-t", "uart"],
        ["--sram", "--tag", "uart"],
        ["--sram", "--tag=uart"],
        ["-r", "-t", "uart"],
        ["-r", "--tag=uart"],
        ["--sram", "-e", "flash_required"],
        ["--sram", "--exclude-tag", "flash_required"],
        ["--sram", "--exclude-tag=flash_required"],
    ):
      tagged_cmd = runner.construct_test_cmd(
          _make_args(extra_args=tag_args),
          "36353831343251190031004D",
      )
      self.assertNotIn("twister-out-flash", tagged_cmd, msg=f"args={tag_args}")

    # Single-use iterators are validated and consumed once across both passes.
    iter_cmd = runner.construct_test_cmd(
        _make_args(
            platform=iter(["npcx9/npcx9m7f"]),
            test_path=iter(["zephyr/test/ec-aic"]),
            test_scenario=iter(["aic.reset"]),
            extra_args=iter(["--sram", "-x=CONFIG_FOO=1"]),
        ),
        "36353831343251190031004D",
    )
    self.assertIn(
        "-p npcx9/npcx9m7f -T zephyr/test/ec-aic -s aic.reset "
        "--sram -x=CONFIG_FOO=1 -e flash_required;",
        iter_cmd,
    )
    self.assertIn(
        "-p npcx9/npcx9m7f -T zephyr/test/ec-aic -s aic.reset "
        "-x=CONFIG_FOO=1 -t flash_required",
        iter_cmd,
    )

  def test_construct_test_cmd_quotes_shell_metacharacters(self):
    cmd = runner.construct_test_cmd(
        _make_args(
            test_scenario=["aic.fan[25]"],
            extra_args=["--sram", "-x=CONFIG_FOO=1"],
        ),
        "36353831343251190031004D",
    )
    self.assertEqual(cmd.count("'aic.fan[25]'"), 2)

    snippet_cmd = runner.construct_test_cmd(
        _make_args(extra_args=["-x=SNIPPET=a;b"]),
        "36353831343251190031004D",
    )
    self.assertIn("'-x=SNIPPET=a;b'", snippet_cmd)

  def test_construct_test_cmd_rejects_disallowed_extra_args(self):
    for bad_args in (
        ["--board-id", "36353831343251190031004E"],
        ["--board-id=OTHER"],
        ["--board=OTHER"],
        ["-d", "/dev/ttyACM9"],
        ["-d/dev/ttyACM9"],
        ["--device-serial", "/dev/ttyACM9"],
        ["--hardware-map", "map.yaml"],
        ["--", "--hardware-map=map.yaml"],
        ["--"],
        ["+/etc/shadow"],
        ["-t", "+/etc/shadow"],
        ["-t", "-r"],
        ["-t=uart"],
        ["-tuart"],
        ["-rb"],
        ["-br"],
        ["--sra"],
        ["--sram=1"],
        ["-v=1"],
        ["-aarm"],
        ["-Xuart_bridge"],
        ["-x", "--board-id=OTHER", "CONFIG_FOO=1"],
        ["-x=FOO=1"],
        ["-x=CMAKE_C_COMPILER=/bin/sh"],
        ["-x=CONFIG_FOO=1\n"],
        ["-x=SNIPPET=sram-only"],
        ["-x=SNIPPET=foo;sram-only"],
        ["--sram", "-x=SNIPPET=a;b"],
        ["-r", "--extra-args", "SNIPPET=a"],
        ["--flash-command=../dagwood/flash.py,--board-id,OTHER"],
        ["--pytest-args=--board-id=OTHER"],
        ["--pre-script=/tmp/evil.sh"],
        ["--gcov-tool=/bin/sh"],
        ["--generate-hardware-map=map.yaml"],
        ["--retry-failed", "abc"],
        ["--retry-failed", "6"],
        ["--retry-failed", "100"],
        ["--retry-failed", "00001"],
        ["--retry-failed"],
        ["-t"],
        [""],
        ["positional"],
    ):
      with self.assertRaises(ValueError, msg=f"args={bad_args}"):
        runner.construct_test_cmd(
            _make_args(extra_args=bad_args),
            "36353831343251190031004D",
        )

  def test_construct_test_cmd_rejects_invalid_structured_args(self):
    valid_id = "36353831343251190031004D"
    for bad_id in ("", "SHORT", "36353831343251190031004D\n",
                   "36353831343251190031004G"):
      with self.assertRaises(ValueError, msg=f"board_id={bad_id!r}"):
        runner.construct_test_cmd(_make_args(), bad_id)
    for overrides in (
        {
            "platform": ["--board-id=OTHER"]
        },
        {
            "platform": ["+/etc/shadow"]
        },
        {
            "platform": ["realtek/rts5912;true"]
        },
        {
            "platform": ["native_sim"]
        },
        {
            "platform": ["unit_testing"]
        },
        {
            "platform": ["realtek/../npcx9/npcx9m7f"]
        },
        {
            "platform": ["it8xxx2/it82002aw", "npcx9/npcx9m7f"]
        },
        {
            "test_path": ["+/etc/shadow"]
        },
        {
            "test_path": ["-T"]
        },
        {
            "test_path": ["zephyr/../etc"]
        },
        {
            "test_scenario": ["--pre-script=x"]
        },
        {
            "test_scenario": ["+/etc/shadow"]
        },
    ):
      with self.assertRaises(ValueError, msg=f"overrides={overrides}"):
        runner.construct_test_cmd(_make_args(**overrides), valid_id)

  def test_merge_twister_results_replaces_filtered_and_appends_new(self):
    primary = json.dumps({
        "testsuites": [
            {
                "name":
                    "aic.i2c",
                "platform":
                    "realtek/rts5912",
                "status":
                    "passed",
                "testcases": [{
                    "identifier": "aic.i2c.basic",
                    "status": "passed",
                }],
            },
            {
                "name":
                    "aic.reset",
                "platform":
                    "realtek/rts5912",
                "status":
                    "filtered",
                "testcases": [{
                    "identifier": "aic.reset",
                    "status": "filtered",
                }],
            },
        ]
    }).encode("utf-8")
    flash = json.dumps({
        "testsuites": [
            {
                "name": "aic.i2c",
                "platform": "realtek/rts5912",
                "status": "filtered",
                "testcases": [],
            },
            {
                "name":
                    "aic.reset",
                "platform":
                    "realtek/rts5912",
                "status":
                    "passed",
                "testcases": [{
                    "identifier": "aic.reset.test_reset_from_active",
                    "status": "passed",
                }],
            },
            {
                "name":
                    "aic.extra",
                "platform":
                    "realtek/rts5912",
                "status":
                    "passed",
                "testcases": [{
                    "identifier": "aic.extra.case",
                    "status": "passed",
                }],
            },
        ]
    }).encode("utf-8")

    merged = json.loads(
        runner.merge_twister_results(primary, flash).decode("utf-8"))
    by_name = {s["name"]: s for s in merged["testsuites"]}
    self.assertEqual(by_name["aic.i2c"]["status"], "passed")
    self.assertEqual(by_name["aic.reset"]["status"], "passed")
    self.assertEqual(
        by_name["aic.reset"]["testcases"][0]["identifier"],
        "aic.reset.test_reset_from_active",
    )
    self.assertEqual(by_name["aic.extra"]["status"], "passed")
    self.assertEqual(runner.merge_twister_results(None, flash), flash)
    self.assertEqual(runner.merge_twister_results(primary, None), primary)
    self.assertEqual(
        runner.merge_twister_results(primary, b"not-json"), primary)
    self.assertEqual(runner.merge_twister_results(b"not-json", flash), flash)
    for bad in (
        b"null",
        b"[]",
        b"[" * 2000,
        b'{"testsuites": null}',
        b'{"testsuites": ["bad"]}',
        b'{"testsuites": [{"name": null, "platform": "p"}]}',
        b'{"testsuites": [{"name": "n", "platform": null}]}',
        b'{"testsuites": [{"name": ["unhashable"], "platform": "p"}]}',
        b'{"testsuites": [{"name": "n", "platform": {}}]}',
        b'{"testsuites": [{"name": "n", "platform": "p", "testcases": null}]}',
        b'{"testsuites": [{"name": "n", "platform": "p", "testcases": ["x"]}]}',
        b'{"testsuites": [{"name": "n", "platform": "p", "testcases": [{"identifier": null}]}]}',
    ):
      self.assertEqual(
          runner.merge_twister_results(primary, bad), primary, msg=f"bad={bad}")
      self.assertEqual(
          runner.merge_twister_results(bad, flash), flash, msg=f"bad={bad}")
      self.assertIsNone(runner.merge_twister_results(bad, None))
      self.assertIsNone(runner.merge_twister_results(None, bad))
      self.assertIsNone(runner.merge_twister_results(bad, b"not-json"))

  def test_merge_twister_results_deduplicates_skipped_and_keeps_conflicts(self):
    primary = json.dumps({
        "testsuites": [
            {
                "name": "aic.reset",
                "platform": "realtek/rts5912",
                "status": "failed",
                "testcases": [],
            },
            {
                "name": "aic.quarantined",
                "platform": "realtek/rts5912",
                "status": "skipped",
                "reason": "Quarantine: flaky",
                "testcases": [],
            },
        ]
    }).encode("utf-8")
    flash = json.dumps({
        "testsuites": [
            {
                "name": "aic.reset",
                "platform": "realtek/rts5912",
                "status": "passed",
                "testcases": [],
            },
            {
                "name": "aic.quarantined",
                "platform": "realtek/rts5912",
                "status": "skipped",
                "reason": "Quarantine: flaky",
                "testcases": [],
            },
        ]
    }).encode("utf-8")
    merged = json.loads(
        runner.merge_twister_results(primary, flash).decode("utf-8"))
    self.assertEqual(
        [(s["name"], s["status"]) for s in merged["testsuites"]],
        [
            ("aic.reset", "failed"),
            ("aic.quarantined", "skipped"),
            ("aic.reset", "passed"),
        ],
    )

    # Duplicate flash suites and unkeyed suites are preserved, not overwritten.
    dup_flash = json.dumps({
        "testsuites": [
            {
                "name": "aic.reset",
                "platform": "realtek/rts5912",
                "status": "failed",
            },
            {
                "name": "aic.reset",
                "platform": "realtek/rts5912",
                "status": "passed",
            },
            {
                "status": "passed"
            },
            {
                "status": "failed"
            },
        ]
    }).encode("utf-8")
    empty_primary = json.dumps({"testsuites": []}).encode("utf-8")
    dup_merged = json.loads(
        runner.merge_twister_results(empty_primary, dup_flash).decode("utf-8"))
    self.assertEqual([s["status"] for s in dup_merged["testsuites"]],
                     ["failed", "passed", "passed", "failed"])

  def test_report_results_handles_invalid_schema_and_null_fields(self):
    zero = {"passed": 0, "failed": 0, "skipped": 0, "total": 0}
    for bad in (
        b'{"testsuites": null}',
        b'{"testsuites": [{"platform": null}]}',
        b'{"testsuites": [{"name": "a", "platform": "p", "status": {}}]}',
        b'{"testsuites": [{"name": "a", "platform": "p", '
        b'"testcases": [{"status": []}]}]}',
    ):
      self.assertEqual(runner.report_results_to_resultdb(bad), zero)

    payload = json.dumps({
        "testsuites": [{
            "name":
                "aic.reset",
            "platform":
                "realtek/rts5912",
            "status":
                "skipped",
            "testcases": [{
                "identifier": "aic.reset.case",
                "status": "skipped",
                "execution_time": 10**400,
                "reason": None,
                "log": None,
            }],
        }]
    }).encode("utf-8")
    with mock.patch.dict("os.environ", {}, clear=True):
      stats = runner.report_results_to_resultdb(payload)
    self.assertEqual(stats, {
        "passed": 0,
        "failed": 0,
        "skipped": 1,
        "total": 1
    })

  def test_extract_twister_json_validates_archive_members(self):

    def make_resp(status=200, body=b""):
      resp = mock.MagicMock()
      resp.status = status
      stream = io.BytesIO(body)
      resp.read.side_effect = stream.read
      return resp

    def make_tar(entries):
      buf = io.BytesIO()
      with tarfile.open(fileobj=buf, mode="w") as tf:
        for info, payload in entries:
          tf.addfile(info, io.BytesIO(payload) if payload is not None else None)
      return buf.getvalue()

    symlink = tarfile.TarInfo(name="twister.json")
    symlink.type = tarfile.SYMTYPE
    symlink.linkname = "/etc/passwd"
    symlink.mtime = 2000

    epoch = tarfile.TarInfo(name="twister.json")
    epoch.size = 2
    epoch.mtime = 0

    wrong_name = tarfile.TarInfo(name="foo_twister.json")
    wrong_name.size = 2
    wrong_name.mtime = 2000

    traversal_name = tarfile.TarInfo(name="foo/../twister.json")
    traversal_name.size = 2
    traversal_name.mtime = 2000

    bad_tar = make_tar([(symlink, None), (epoch, b"{}"), (wrong_name, b"{}"),
                        (traversal_name, b"{}")])
    conn = mock.MagicMock()
    conn.getresponse.side_effect = [
        make_resp(200, bad_tar),
        make_resp(200, b"not-a-tar"),
    ]
    # pylint: disable=protected-access
    res = runner._extract_twister_json(
        conn,
        "cid",
        ["/p 1", "/p2"],
        run_start_ts=2000.0,
    )
    self.assertIsNone(res)
    self.assertEqual(
        conn.request.call_args_list[0].args,
        ("GET", "/containers/cid/archive?path=/p%201"),
    )
    conn.close.assert_not_called()

    conn.getresponse.side_effect = [
        make_resp(200, b"x" * 20),
        make_resp(500, b"e" * 20),
    ]
    # pylint: disable=protected-access
    self.assertIsNone(
        runner._extract_twister_json(conn, "cid", ["/p3", "/p3b"],
                                     run_start_ts=2000.0, max_bytes=10))
    self.assertEqual(conn.close.call_count, 2)

    # Reject NaN mtime, sparse members, and excessive member count.
    nan_info = tarfile.TarInfo(name="twister.json")
    nan_info.size = 2
    nan_info.mtime = float("nan")
    sparse_info = tarfile.TarInfo(name="twister.json")
    sparse_info.type = tarfile.GNUTYPE_SPARSE
    sparse_info.size = 2
    sparse_info.mtime = 2005
    pax_sparse_info = tarfile.TarInfo(name="twister.json")
    pax_sparse_info.sparse = [(0, 2)]
    pax_sparse_info.size = 2
    pax_sparse_info.mtime = 2005
    fake_tf = mock.MagicMock()
    fake_tf.__enter__.return_value = fake_tf
    fake_tf.__iter__.return_value = iter(
        [nan_info, sparse_info, pax_sparse_info])
    conn.getresponse.side_effect = [make_resp(200, b"0" * 16)]
    with mock.patch("runner.tarfile.open", return_value=fake_tf):
      # pylint: disable=protected-access
      self.assertIsNone(
          runner._extract_twister_json(conn, "cid", ["/p4"],
                                       run_start_ts=2000.0))

    # Member after MAX_ARCHIVE_MEMBERS is ignored.
    filler = [tarfile.TarInfo(name=f"x{i}") for i in range(20)]
    valid_late = tarfile.TarInfo(name="twister.json")
    valid_late.size = 2
    valid_late.mtime = 2005
    fake_tf.__iter__.return_value = iter(filler + [valid_late])
    conn.getresponse.side_effect = [make_resp(200, b"0" * 16)]
    with mock.patch("runner.tarfile.open", return_value=fake_tf):
      # pylint: disable=protected-access
      self.assertIsNone(
          runner._extract_twister_json(conn, "cid", ["/p4b"],
                                       run_start_ts=2000.0))

    conn.getresponse.side_effect = [make_resp(200, b"0" * 16)]
    with mock.patch("runner.tarfile.open", side_effect=ValueError("bad pax")):
      # pylint: disable=protected-access
      self.assertIsNone(
          runner._extract_twister_json(conn, "cid", ["/p5"],
                                       run_start_ts=2000.0))

  def test_construct_test_cmd_exit_code_propagation(self):
    cmd = runner.construct_test_cmd(
        _make_args(skip_dagwood_firmware_update=True),
        "36353831343251190031004D",
    )
    tail = cmd.split("flash_rc=$?; ", 1)[1].rstrip(")")
    for sram_rc, flash_rc, expected in (
        (0, 0, 0),
        (2, 0, 2),
        (0, 3, 3),
        (2, 3, 2),
    ):
      proc = subprocess.run(
          ["bash", "-c", f"sram_rc={sram_rc}; flash_rc={flash_rc}; {tail}"],
          check=False,
      )
      self.assertEqual(proc.returncode, expected)

  @mock.patch("runner.http.client.HTTPSConnection")
  @mock.patch("runner.time.time", return_value=2000.0)
  def test_run_docker_container_merges_fresh_and_ignores_stale_flash(
      self, _mock_time, mock_https_cls):

    def make_tar(mtime, payload):
      buf = io.BytesIO()
      with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name="twister.json")
        info.size = len(payload)
        info.mtime = mtime
        tf.addfile(info, io.BytesIO(payload))
      return buf.getvalue()

    def make_resp(status=200, body=b""):
      resp = mock.MagicMock()
      resp.status = status
      stream = io.BytesIO(body)
      resp.read.side_effect = stream.read
      return resp

    primary_payload = json.dumps({
        "testsuites": [{
            "name": "aic.reset",
            "platform": "realtek/rts5912",
            "status": "filtered",
            "testcases": [],
        }]
    }).encode("utf-8")
    flash_payload = json.dumps({
        "testsuites": [{
            "name": "aic.reset",
            "platform": "realtek/rts5912",
            "status": "passed",
            "testcases": [],
        }]
    }).encode("utf-8")

    conn = mock.MagicMock()
    mock_https_cls.return_value = conn
    conn.getresponse.side_effect = [
        make_resp(200, b'{"Id": "abcdef1234567890"}'),
        make_resp(204),
        make_resp(200),
        make_resp(200, b'{"StatusCode": 0}'),
        make_resp(200, make_tar(2005, primary_payload)),
        make_resp(200, make_tar(2006, flash_payload)),
        make_resp(204),
    ]
    _, rc, merged_bytes = runner.run_docker_container(
        _make_args(extra_args=["--sram"]), mock.Mock(),
        "36353831343251190032001A")
    self.assertEqual(rc, 0)
    self.assertEqual(
        json.loads(merged_bytes.decode("utf-8"))["testsuites"][0]["status"],
        "passed",
    )

    # Stale flash archive is ignored, preserving primary results.
    conn.getresponse.side_effect = [
        make_resp(200, b'{"Id": "abcdef1234567890"}'),
        make_resp(204),
        make_resp(200),
        make_resp(200, b'{"StatusCode": 0}'),
        make_resp(200, make_tar(2005, primary_payload)),
        make_resp(200, make_tar(1000, flash_payload)),
        make_resp(204),
    ]
    _, rc, stale_bytes = runner.run_docker_container(
        _make_args(extra_args=["--sram"]), mock.Mock(),
        "36353831343251190032001A")
    self.assertEqual(rc, 0)
    self.assertEqual(stale_bytes, primary_payload)

    # Non-SRAM runs skip the flash archive GET.
    conn.request.reset_mock()
    conn.getresponse.side_effect = [
        make_resp(200, b'{"Id": "abcdef1234567890"}'),
        make_resp(204),
        make_resp(200),
        make_resp(200, b'{"StatusCode": 0}'),
        make_resp(200, make_tar(2005, primary_payload)),
        make_resp(204),
    ]
    _, rc, non_sram_bytes = runner.run_docker_container(
        _make_args(extra_args=[]), mock.Mock(), "36353831343251190032001A")
    self.assertEqual(rc, 0)
    self.assertEqual(non_sram_bytes, primary_payload)
    requested_paths = [c.args[1] for c in conn.request.call_args_list]
    self.assertFalse(any("twister-out-flash" in p for p in requested_paths))

  @mock.patch("runner.http.client.HTTPSConnection")
  @mock.patch("runner.time.time", return_value=2000.0)
  def test_run_docker_container_ignores_stale_twister_json(
      self, _mock_time, mock_https_cls):
    conn = mock.MagicMock()
    mock_https_cls.return_value = conn

    def make_tar(mtime, payload):
      buf = io.BytesIO()
      with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name="twister.json")
        info.size = len(payload)
        info.mtime = mtime
        tf.addfile(info, io.BytesIO(payload))
      return buf.getvalue()

    def make_resp(status=200, body=b""):
      resp = mock.MagicMock()
      resp.status = status
      stream = io.BytesIO(body)
      resp.read.side_effect = stream.read
      return resp

    stale_tar = make_tar(1000, b'{"testsuites": []}')
    conn.getresponse.side_effect = [
        make_resp(200,
                  json.dumps({
                      "Id": "abcdef1234567890"
                  }).encode("utf-8")),
        make_resp(204, b""),
        make_resp(200, b""),
        make_resp(200,
                  json.dumps({
                      "StatusCode": 1
                  }).encode("utf-8")),
        make_resp(200, stale_tar),
        make_resp(404, b""),
        make_resp(404, b""),
        make_resp(204, b""),
    ]

    args = _make_args()
    _, exit_code, twister_bytes = runner.run_docker_container(
        args, mock.Mock(), "36353831343251190032001A")
    self.assertEqual(exit_code, 1)
    self.assertIsNone(twister_bytes)

  @mock.patch("runner.time.sleep")
  def test_fetch_manifest_snapshot_retries_transient_503(self, mock_sleep):
    commit_json = b")]}'\n" + json.dumps({
        "commit": "deadbeef" * 5,
        "message": "Snapshot\n\nCr-Commit-Position: refs/heads/snapshot@{#99}",
    }).encode("utf-8")
    xml_b64 = base64.b64encode(
        b'<manifest><project path="src/platform/ec" revision="abc123"/>'
        b"</manifest>")

    call_count = {"n": 0}

    def fake_urlopen(url, **_kwargs):
      call_count["n"] += 1
      if call_count["n"] == 1:
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", {},
                                     io.BytesIO(b""))
      resp = mock.MagicMock()
      resp.read.return_value = commit_json if "format=JSON" in url else xml_b64
      resp.__enter__.return_value = resp
      return resp

    with mock.patch("runner.urllib.request.urlopen", side_effect=fake_urlopen):
      mc, revs = runner.fetch_manifest_snapshot()

    self.assertEqual(mc["id"], "deadbeef" * 5)
    self.assertEqual(mc["position"], 99)
    self.assertEqual(revs, {"/workspace/src/platform/ec": "abc123"})
    mock_sleep.assert_called_once_with(runner.MANIFEST_FETCH_BACKOFF_SECS)

  def test_construct_test_cmd_sync_resets_and_cleans_unconditionally(self):
    args = _make_args(skip_dagwood_firmware_update=True)
    cmd = runner.construct_test_cmd(
        args,
        "36353831343251190031004D",
        repo_revisions={"/workspace/src/platform/ec": "deadbeef"},
    )
    self.assertIn(
        'else echo "[*] /workspace/src/platform/ec already at deadbeef"; fi && '
        'git -C "/workspace/src/platform/ec" reset --hard --quiet "deadbeef" '
        '&& git -C "/workspace/src/platform/ec" clean -ffd --quiet;',
        cmd,
    )

  def test_construct_test_cmd_sync_cleans_dirty_and_untracked_when_at_rev(self):
    with tempfile.TemporaryDirectory() as tmpdir:
      repo_dir = os.path.join(tmpdir, "ec")
      os.makedirs(repo_dir)
      git_env = {
          **os.environ,
          "GIT_AUTHOR_NAME": "Test",
          "GIT_AUTHOR_EMAIL": "test@example.com",
          "GIT_COMMITTER_NAME": "Test",
          "GIT_COMMITTER_EMAIL": "test@example.com",
      }
      subprocess.run(["git", "init", repo_dir], check=True, capture_output=True)
      with open(os.path.join(repo_dir, ".gitignore"), "w",
                encoding="utf-8") as f:
        f.write("build/\n*.egg-info/\n")
      tracked_path = os.path.join(repo_dir, "tracked.txt")
      with open(tracked_path, "w", encoding="utf-8") as f:
        f.write("clean\n")
      subprocess.run(
          ["git", "-C", repo_dir, "add", ".gitignore", "tracked.txt"],
          check=True,
          capture_output=True,
      )
      subprocess.run(
          ["git", "-C", repo_dir, "commit", "-m", "init"],
          check=True,
          env=git_env,
          capture_output=True,
      )
      rev = subprocess.check_output(
          ["git", "-C", repo_dir, "rev-parse", "HEAD"],
          text=True,
      ).strip()

      with open(tracked_path, "w", encoding="utf-8") as f:
        f.write("dirty\n")
      untracked_dir = os.path.join(repo_dir, "zephyr", "test", "ec-aic",
                                   "benchmark")
      os.makedirs(untracked_dir)
      with open(os.path.join(untracked_dir, "test.c"), "w",
                encoding="utf-8") as f:
        f.write("/* wip */\n")
      ignored_bin = os.path.join(repo_dir, "build", "out.bin")
      os.makedirs(os.path.dirname(ignored_bin))
      with open(ignored_bin, "wb") as f:
        f.write(b"bin")
      ignored_egg = os.path.join(repo_dir, "zephyr", "zmake", "zmake.egg-info",
                                 "PKG-INFO")
      os.makedirs(os.path.dirname(ignored_egg))
      with open(ignored_egg, "w", encoding="utf-8") as f:
        f.write("Name: zephyr-chrome-utils\n")

      cmd = runner.construct_test_cmd(
          _make_args(skip_dagwood_firmware_update=True),
          "36353831343251190031004D",
          repo_revisions={repo_dir: rev},
      )
      prefix = ("rm -f /workspace/src/platform/ec/twister-out/twister.json "
                "/workspace/twister-out/twister.json "
                "/workspace/src/platform/ec/twister-out-flash/twister.json && ")
      suffix = " && cd /workspace/src/platform/ec && "
      sync_step = cmd[len(prefix):cmd.index(suffix)]

      subprocess.run(["bash", "-c", sync_step], check=True, capture_output=True)

      with open(tracked_path, "r", encoding="utf-8") as f:
        self.assertEqual(f.read(), "clean\n")
      self.assertFalse(os.path.exists(untracked_dir))
      self.assertTrue(os.path.exists(ignored_bin))
      self.assertTrue(os.path.exists(ignored_egg))

  def test_main_fails_when_manifest_snapshot_fetch_fails(self):
    with tempfile.TemporaryDirectory() as tmpdir:
      out_json = os.path.join(tmpdir, "out.json")
      args = _make_args(output_json=out_json)
      with mock.patch("runner.parse_args", return_value=args), \
           mock.patch("runner.get_docker_ssl_context",
                      return_value=mock.Mock()), \
           mock.patch("runner.fetch_manifest_snapshot",
                      return_value=(None, {})), \
           mock.patch("runner.run_docker_container") as mock_docker:
        with self.assertRaises(SystemExit) as cm:
          runner.main()

      self.assertEqual(cm.exception.code, 1)
      mock_docker.assert_not_called()
      with open(out_json, "r", encoding="utf-8") as f:
        stats = json.load(f)
      self.assertEqual(
          stats,
          {
              "passed": 0,
              "failed": 0,
              "skipped": 0,
              "total": 0,
              "exit_code": 1,
          },
      )


if __name__ == "__main__":
  unittest.main()
