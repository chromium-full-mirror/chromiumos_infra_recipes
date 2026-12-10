#!/usr/bin/env vpython3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for test_dagwood_firmware.resources/runner.py."""

import argparse
import io
import json
import os
import tempfile
import unittest
from unittest import mock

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


if __name__ == "__main__":
  unittest.main()
