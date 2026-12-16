#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Runner script executed by test_dagwood_firmware recipe on Satlab Swarming bots.

Interacts with the Satlab host Docker daemon (192.168.231.1:2376) to execute
EC hardware tests in the ec-builder:latest container, streams stdout/stderr,
extracts twister.json via the Docker archive API, and posts granular test results
to ResultSink / ResultDB.
"""

import argparse
import base64
from datetime import datetime
from datetime import timezone
import html
import http.client
import io
import json
import math
import os
import re
import ssl
import struct
import sys
import tarfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

EC_BUG_COMPONENT_ID = 167114
DEFAULT_BUILDER_NAME = "ec-dagwood-nightly"
DAGWOOD_SERIAL_RE = re.compile(r"^\s*(?:dagwood-)?([0-9A-Fa-f]{24})\s*$")
MANIFEST_HOST = "chromium.googlesource.com"
MANIFEST_PROJECT = "chromiumos/manifest"
MANIFEST_SNAPSHOT_REF = "refs/heads/snapshot"
# Retry Gitiles snapshot lookups with linear backoff (5s, 10s) to ride out
# transient HTTP 503 responses before failing the build.
MANIFEST_FETCH_ATTEMPTS = 3
MANIFEST_FETCH_BACKOFF_SECS = 5
# ResultDB ResultSink enforces a hard 4096-byte UTF-8 limit on
# TestResult.summary_html; exceeding it rejects the whole batch with HTTP 400.
MAX_SUMMARY_HTML_BYTES = 4096
# ResultDB caps FailureReason.primary_error_message at 1024 UTF-8 bytes.
MAX_PRIMARY_ERROR_BYTES = 1024
# ResultDB requires start_time + duration <= now + 10m0s. When start_time is
# omitted and defaults to now, cap duration at 9m (540s) for a 1m safety margin.
DEFAULT_MAX_DURATION_SECS = 540.0
# Reject twister.json files whose mtime predates container start (with 5s
# tolerance for filesystem timestamp rounding) so a failed container setup
# cannot re-upload stale results from the persistent workspace.
STALE_TWISTER_MTIME_SKEW_SECS = 5

# Maps snapshot.xml <project path="..."> attributes to container paths.
SNAPSHOT_REPO_MAP = {
    "src/platform/ec":
        "/workspace/src/platform/ec",
    "src/platform/dagwood":
        "/workspace/src/platform/dagwood",
    "src/third_party/zephyrproject":
        "/workspace/src/third_party/zephyrproject",
    "src/third_party/pigweed":
        "/workspace/src/third_party/pigweed",
    "src/third_party/u-boot/files":
        "/workspace/src/third_party/u-boot",
    "src/third_party/chromiumos-overlay":
        ("/workspace/src/third_party/chromiumos-overlay"),
}


def parse_args():
  parser = argparse.ArgumentParser(description="Dagwood Hardware Test Runner")
  parser.add_argument("--platform", action="append", default=[],
                      help="Target EC platform (can be repeated)")
  parser.add_argument("--test-path", action="append", default=[],
                      help="Test directory (can be repeated)")
  parser.add_argument("--test-scenario", action="append", default=[],
                      help="Specific scenario/suite (can be repeated)")
  parser.add_argument("--extra-args", action="append", default=[],
                      help="Extra arguments for dagwood (can be repeated)")
  parser.add_argument(
      "--skip-update",
      action="store_true",
      help="Skip syncing workspace repos to manifest snapshot on startup",
  )
  parser.add_argument(
      "--skip-dagwood-firmware-update",
      action="store_true",
      help="Skip building and flashing Dagwood fixture firmware via DFU",
  )
  parser.add_argument(
      "--manifest-commit",
      default="",
      help="Optional chromiumos/manifest commit SHA or ref to sync to",
  )
  parser.add_argument(
      "--builder-name",
      default=DEFAULT_BUILDER_NAME,
      help="LUCI Buildbucket builder name for ResultDB tags",
  )

  # --output-json is automatically populated by the recipe engine.
  parser.add_argument("--output-json", default="",
                      help="Path to write JSON execution summary")

  # Satlab always uses the 192.168.231.1/24 subnet and always uses
  # port 2376 for the TLS Docker daemon.
  parser.add_argument("--host", default="192.168.231.1",
                      help="Satlab host Docker IP")
  parser.add_argument("--port", type=int, default=2376,
                      help="Satlab host Docker port")
  return parser.parse_args()


def fetch_manifest_snapshot(commit_or_ref=MANIFEST_SNAPSHOT_REF):
  """Fetches the ChromeOS manifest snapshot commit and parses snapshot.xml.

  Returns:
    (manifest_commit_dict, repo_revisions_dict) or (None, {}) on failure.
  """
  ref = commit_or_ref or MANIFEST_SNAPSHOT_REF
  base_url = f"https://{MANIFEST_HOST}/{MANIFEST_PROJECT}/+/{ref}"
  last_err = None
  for attempt in range(1, MANIFEST_FETCH_ATTEMPTS + 1):
    try:
      with urllib.request.urlopen(f"{base_url}?format=JSON",
                                  timeout=30) as resp:
        raw = resp.read().decode("utf-8")
      commit_data = json.loads(raw.lstrip(")]}'\n"))
      commit_id = commit_data["commit"]
      msg = commit_data.get("message", "")
      m = re.search(
          r"^Cr-Commit-Position:\s*refs/heads/\S+@\{#(\d+)\}",
          msg,
          re.M,
      )
      position = int(m.group(1)) if m else 0

      xml_url = (f"https://{MANIFEST_HOST}/{MANIFEST_PROJECT}/+/"
                 f"{commit_id}/snapshot.xml?format=TEXT")
      with urllib.request.urlopen(xml_url, timeout=30) as resp:
        xml_bytes = base64.b64decode(resp.read())
      root = ET.fromstring(xml_bytes)

      repo_revisions = {}
      for proj in root.findall("project"):
        path = proj.attrib.get("path")
        rev = proj.attrib.get("revision")
        if path in SNAPSHOT_REPO_MAP and rev:
          repo_revisions[SNAPSHOT_REPO_MAP[path]] = rev

      manifest_commit = {
          "host": MANIFEST_HOST,
          "project": MANIFEST_PROJECT,
          "ref": MANIFEST_SNAPSHOT_REF,
          "id": commit_id,
      }
      if position:
        manifest_commit["position"] = position

      print(f"[*] Resolved manifest snapshot: {commit_id} "
            f"({len(repo_revisions)} workspace repos)")
      return manifest_commit, repo_revisions
    # pylint: disable=broad-exception-caught
    except Exception as e:
      last_err = e
      if attempt < MANIFEST_FETCH_ATTEMPTS:
        # Linear backoff before retrying transient Gitiles/network failures.
        print(
            f"[!] Warning: Attempt {attempt}/{MANIFEST_FETCH_ATTEMPTS} "
            f"failed to fetch manifest snapshot ({ref}): {e}; retrying...",
            file=sys.stderr,
        )
        time.sleep(MANIFEST_FETCH_BACKOFF_SECS * attempt)

  print(
      f"[!] Warning: Failed to fetch manifest snapshot ({ref}): {last_err}",
      file=sys.stderr,
  )
  return None, {}


def get_docker_ssl_context():
  cert_dir = os.environ.get("DOCKER_CERT_PATH", "/var/run/docker-certs")
  ca_pem = os.path.join(cert_dir, "ca.pem")
  cert_pem = os.path.join(cert_dir, "cert.pem")
  key_pem = os.path.join(cert_dir, "key.pem")

  if os.path.exists(ca_pem) and os.path.exists(cert_pem) and os.path.exists(
      key_pem):
    ctx = ssl.create_default_context(cafile=ca_pem)
    ctx.load_cert_chain(certfile=cert_pem, keyfile=key_pem)
    return ctx
  return None


def resolve_board_id():
  """Extracts the required 24-hex Dagwood USB serial from SKYLAB_DUT_ID."""
  dut_id = os.environ.get("SKYLAB_DUT_ID", "")
  m = DAGWOOD_SERIAL_RE.match(dut_id)
  if not m:
    raise ValueError("SKYLAB_DUT_ID must be '<24-hex-serial>' or "
                     f"'dagwood-<24-hex-serial>', got {dut_id!r}")
  return m.group(1).upper()


def resolve_workspace_host_dir(board_id):
  """Returns an isolated per-bot host workspace path on multi-board Satlabs."""
  bot_id = os.environ.get("SWARMING_BOT_ID", "").strip()
  if bot_id.startswith("crossk-"):
    bot_id = bot_id[len("crossk-"):]
  safe_bot = re.sub(r"[^A-Za-z0-9_.-]+", "_", bot_id).strip("._-")
  if safe_bot:
    return f"/usr/local/ec-workspaces/{safe_bot}"
  return f"/usr/local/ec-workspaces/dagwood-{board_id}"


def construct_test_cmd(args, board_id, repo_revisions=None):
  # Build the dagwood helper script command line.
  cmd_parts = ["./dagwood", "--board-id", board_id]
  platforms = args.platform if args.platform else ["realtek/rts5912"]
  for p in platforms:
    cmd_parts.extend(["-p", p])
  for tp in args.test_path:
    cmd_parts.extend(["-T", tp])
  for sc in args.test_scenario:
    cmd_parts.extend(["-s", sc])
  for extra in args.extra_args:
    cmd_parts.append(extra)

  steps = [
      "rm -f /workspace/src/platform/ec/twister-out/twister.json "
      "/workspace/twister-out/twister.json"
  ]
  if repo_revisions and not args.skip_update:
    sync_cmds = []
    for repo_dir, rev in sorted(repo_revisions.items()):
      sync_cmds.append(
          f'(if [ -d "{repo_dir}/.git" ]; then '
          f'cur="$(git -C "{repo_dir}" rev-parse HEAD 2>/dev/null || true)"; '
          f'if [ "$cur" != "{rev}" ]; then '
          f'echo "[*] Syncing {repo_dir} to {rev}..."; '
          f'git -C "{repo_dir}" fetch --depth=1 --quiet origin "{rev}"; '
          f'else echo "[*] {repo_dir} already at {rev}"; fi && '
          f'git -C "{repo_dir}" reset --hard --quiet "{rev}" && '
          f'git -C "{repo_dir}" clean -ffd --quiet; '
          f'fi) &')
    sync_cmds.append("wait")
    steps.append(" ".join(sync_cmds))

  if not args.skip_dagwood_firmware_update:
    steps.append(
        "cd /workspace/src/platform/dagwood && "
        f"./build_from_chroot.py -f --flasher dfu --board-id {board_id}")

  # dagwood helper script must be run from the EC directory.
  steps.append(f"cd /workspace/src/platform/ec && {' '.join(cmd_parts)}")

  return " && ".join(steps)


def run_docker_container(args, ctx, board_id, repo_revisions=None):
  conn = http.client.HTTPSConnection(args.host, args.port, context=ctx)

  # Isolate each Swarming bot's persistent workspace under
  # /usr/local/ec-workspaces/<dut_name> so concurrent builders on a multi-board
  # Satlab do not race on git checkouts or twister-out, share /dev/shm so
  # concurrent containers coordinate DFU mode switches via
  # /dev/shm/dagwood-dfu.lock, bind-mount /dev so USB and ttyACM device nodes
  # remain accessible, and mount /run/udev (with HostConfig.NetworkMode="host")
  # so libusb/libudev receives kernel/udev netlink hotplug events when Dagwood
  # re-enumerates across DFU firmware updates.
  workspace_dir = resolve_workspace_host_dir(board_id)
  binds = [
      f"{workspace_dir}:/workspace",
      "/dev:/dev",
      "/dev/shm:/dev/shm",
      "/run/udev:/run/udev:ro",
  ]

  shell_cmd = construct_test_cmd(args, board_id, repo_revisions=repo_revisions)
  container_cmd = ["bash", "-c", shell_cmd]

  payload = {
      "Image": "ec-builder:latest",
      "Cmd": container_cmd,
      "Tty": False,
      "HostConfig": {
          "Privileged": True,
          "NetworkMode": "host",
          "Binds": binds,
      },
  }

  print(
      f"[*] Connecting to Docker daemon at https://{args.host}:{args.port}...")
  print(f"[*]     ec-builder command: {shell_cmd}")
  conn.request(
      "POST",
      "/containers/create",
      body=json.dumps(payload),
      headers={"Content-Type": "application/json"},
  )
  resp = json.loads(conn.getresponse().read().decode("utf-8"))
  if "Id" not in resp:
    print(f"[!] Docker create failed: {resp}", file=sys.stderr)
    return None, 1, None

  cid = resp["Id"]
  print(f"[*] Started container: {cid[:12]}")

  twister_bytes = None
  exit_code = 1
  run_start_ts = time.time()
  try:
    conn.request("POST", f"/containers/{cid}/start")
    start_resp = conn.getresponse()
    if start_resp.status not in (200, 204):
      print(
          f"[!] Docker start failed ({start_resp.status}): {start_resp.read().decode()}",
          file=sys.stderr)
      return cid, 1, None
    start_resp.read()

    conn.request("GET", f"/containers/{cid}/logs?stdout=1&stderr=1&follow=1")
    log_resp = conn.getresponse()
    while True:
      hdr = log_resp.read(8)
      if not hdr or len(hdr) < 8:
        break
      stream_type, length = struct.unpack(">BxxxI", hdr)
      data = b""
      while len(data) < length:
        chunk = log_resp.read(length - len(data))
        if not chunk:
          break
        data += chunk
      out_stream = sys.stderr if stream_type == 2 else sys.stdout
      out_stream.write(data.decode("utf-8", errors="replace"))
      out_stream.flush()

    conn.request("POST", f"/containers/{cid}/wait")
    wait_resp = json.loads(conn.getresponse().read().decode("utf-8"))
    exit_code = wait_resp.get("StatusCode", 1)
    print(f"[*] Container finished with exit code {exit_code}")

    # Extract twister.json via archive API
    for path in [
        "/workspace/src/platform/ec/twister-out/twister.json",
        "/workspace/twister-out/twister.json",
    ]:
      conn.request("GET", f"/containers/{cid}/archive?path={path}")
      arch_resp = conn.getresponse()
      if arch_resp.status != 200:
        arch_resp.read()
        continue

      with tarfile.open(fileobj=io.BytesIO(arch_resp.read())) as tf:
        for member in tf.getmembers():
          if member.name.endswith("twister.json"):
            if (member.mtime and
                member.mtime < run_start_ts - STALE_TWISTER_MTIME_SKEW_SECS):
              print(
                  f"[!] Ignoring stale twister.json from {path} "
                  f"(mtime={member.mtime}, run_start={int(run_start_ts)})",
                  file=sys.stderr,
              )
              continue
            extracted = tf.extractfile(member)
            if extracted:
              twister_bytes = extracted.read()
              print(
                  f"[*] Successfully extracted twister.json ({len(twister_bytes)} bytes) from container"
              )
      if twister_bytes is not None:
        break

  finally:
    print(f"[*] Cleaning up container {cid[:12]}...")
    try:
      conn.request("DELETE", f"/containers/{cid}?force=1")
      conn.getresponse().read()
    # pylint: disable=broad-exception-caught
    except Exception as e:
      print(f"[!] Warning deleting container {cid[:12]}: {e}", file=sys.stderr)

  return cid, exit_code, twister_bytes


def truncate_utf8_bytes(text, max_bytes=MAX_PRIMARY_ERROR_BYTES):
  """Truncates text so its UTF-8 encoding fits within max_bytes."""
  if max_bytes <= 0:
    return ""
  encoded = text.encode("utf-8")
  if len(encoded) <= max_bytes:
    return text
  # errors="ignore" drops any incomplete trailing multi-byte UTF-8 sequence.
  return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _truncate_escaped_text(text, max_bytes, keep_tail=True):
  """HTML-escapes text and truncates it to fit within max_bytes UTF-8 bytes."""
  if max_bytes <= 0:
    return ""
  escaped = html.escape(text)
  if len(escaped.encode("utf-8")) <= max_bytes:
    return escaped

  # Binary-search the longest character slice whose HTML-escaped UTF-8 encoding
  # fits in the byte budget. Slicing raw characters before escaping avoids
  # splitting multi-byte UTF-8 sequences or HTML entities (e.g. &lt;, &quot;).
  marker = "... (truncated)\n" if keep_tail else "... (truncated)"
  marker_bytes = len(marker.encode("utf-8"))
  if max_bytes <= marker_bytes:
    lo, hi = 0, len(text)
    while lo < hi:
      mid = (lo + hi + 1) // 2
      candidate = html.escape(text[-mid:] if keep_tail else text[:mid])
      if len(candidate.encode("utf-8")) <= max_bytes:
        lo = mid
      else:
        hi = mid - 1
    if lo == 0:
      return ""
    return html.escape(text[-lo:] if keep_tail else text[:lo])

  budget = max_bytes - marker_bytes
  lo, hi = 0, len(text)
  while lo < hi:
    mid = (lo + hi + 1) // 2
    candidate = html.escape(text[-mid:] if keep_tail else text[:mid])
    if len(candidate.encode("utf-8")) <= budget:
      lo = mid
    else:
      hi = mid - 1
  slice_text = (text[-lo:] if keep_tail else text[:lo]) if lo > 0 else ""
  escaped_slice = html.escape(slice_text)
  return (marker + escaped_slice) if keep_tail else (escaped_slice + marker)


def build_summary_html(
    status,
    dur,
    reason,
    log_text,
    max_bytes=MAX_SUMMARY_HTML_BYTES,
):
  """Builds a ResultDB summaryHtml string guaranteed to be <= max_bytes."""
  prefix = ""
  if reason:
    prefix_overhead = len(b"<b>Reason:</b> <br>")
    # Reserve at least 128 bytes for the body (<pre>...</pre> or <p>...</p>)
    # so a verbose reason cannot crowd out the failure log completely.
    reason_budget = max(0, max_bytes - prefix_overhead - 128)
    escaped_reason = _truncate_escaped_text(reason, reason_budget,
                                            keep_tail=False)
    prefix = f"<b>Reason:</b> {escaped_reason}<br>"

  remaining = max_bytes - len(prefix.encode("utf-8"))
  if log_text:
    tag_overhead = len(b"<pre></pre>")
    if remaining > tag_overhead:
      # Keep the tail of failure logs so pytest/ztest assertion summaries at
      # the end of long tracebacks remain visible within the 4096-byte cap.
      escaped_log = _truncate_escaped_text(log_text, remaining - tag_overhead,
                                           keep_tail=True)
      return f"{prefix}<pre>{escaped_log}</pre>"
    return prefix

  body = f"<p>Test {html.escape(str(status))} in {dur:.2f}s</p>"
  if len(body.encode("utf-8")) <= remaining:
    return prefix + body
  return prefix


def _parse_rfc3339_utc(ts_str):
  """Parses an RFC3339 timestamp string into a UTC-aware datetime."""
  if not ts_str:
    return None
  try:
    normalized = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return dt
  except ValueError:
    return None


def sanitize_duration(raw_dur, tc_name, start_dt=None, now_dt=None):
  """Clamps execution duration so start_time + duration stays valid in ResultDB."""
  try:
    dur = float(raw_dur)
  except (ValueError, TypeError):
    return 0.0
  if not math.isfinite(dur) or dur < 0.0:
    return 0.0

  if now_dt is None:
    now_dt = datetime.now(timezone.utc)
  # No single test can legitimately run longer than the container itself.
  # Clamping to now - start_dt prevents bogus device-reported durations (e.g.
  # EC timer wraps) from violating ResultDB's start_time + duration <= now + 10m
  # validation check.
  if start_dt is not None:
    max_dur = max(0.0, (now_dt - start_dt).total_seconds())
  else:
    max_dur = DEFAULT_MAX_DURATION_SECS

  if dur > max_dur:
    print(
        f"[!] Clamping bogus duration {dur:.3f}s -> {max_dur:.3f}s "
        f"for {tc_name}",
        file=sys.stderr,
    )
    return max_dur
  return dur


def _post_result_chunk(url, headers, chunk):
  """Posts a batch of test results to ResultSink and returns the count posted."""
  req = urllib.request.Request(
      url,
      data=json.dumps({
          "testResults": chunk
      }).encode("utf-8"),
      headers=headers,
  )
  with urllib.request.urlopen(req) as resp:
    resp.read()
  return len(chunk)


def report_results_to_resultdb(
    twister_bytes,
    start_time=None,
    builder_name=DEFAULT_BUILDER_NAME,
):
  if not twister_bytes:
    print("[*] No twister data to report to ResultDB.")
    return {"passed": 0, "failed": 0, "skipped": 0, "total": 0}

  now_dt = datetime.now(timezone.utc)
  start_dt = _parse_rfc3339_utc(start_time) if start_time else None
  if not start_time:
    start_time = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

  bot_id = os.environ.get("SWARMING_BOT_ID", "")

  try:
    twister_data = json.loads(twister_bytes.decode("utf-8"))
  # pylint: disable=broad-exception-caught
  except Exception as e:
    print(f"[!] Error parsing twister JSON: {e}", file=sys.stderr)
    return {"passed": 0, "failed": 0, "skipped": 0, "total": 0}

  sink = None
  luci_ctx_path = os.environ.get("LUCI_CONTEXT")
  if luci_ctx_path and os.path.exists(luci_ctx_path):
    try:
      with open(luci_ctx_path, "r", encoding="utf-8") as f:
        sink = json.load(f).get("result_sink")
    # pylint: disable=broad-exception-caught
    except Exception as e:
      print(f"[!] Failed to read LUCI_CONTEXT: {e}", file=sys.stderr)

  test_results = []
  passed = failed = skipped = 0

  # Example format of twister.json
  #
  # "testsuites":[
  #     {
  #         "name":"aic.fan",
  #         "platform":"npcx9/npcx9m7f",
  #         ...
  #         "status":"passed",
  #         "execution_time":"20.62",
  #         "build_time":"19.07",
  #         "testcases":[
  #             {
  #                 "identifier":"aic.fan.test_fan_pwm[25]",
  #                 "execution_time":"10.43",
  #                 "status":"passed"
  #             },
  #             ...
  #             {
  #                 "identifier":"shell.core.sh.shell_readline_canceled",
  #                 "execution_time":"0.00",
  #                 "status":"skipped",
  #                 "reason":"ztest skip"
  #             },

  for suite in twister_data.get("testsuites", []):
    suite_name = suite.get("name", "unknown")
    suite_status = str(suite.get("status") or "").lower()
    # Most platform names include "/", replace with "." which is safe
    # to use with ResultDB.
    platform = suite.get("platform", "aic")
    safe_platform = platform.replace("/", ".")
    for tc in suite.get("testcases", []):
      tc_name = tc.get("identifier", tc.get("name", "test"))
      raw_status = tc.get("status")
      st = str(raw_status).lower() if raw_status is not None else "none"
      if st == "none" and suite_status == "passed":
        # When SRAM-loaded EC images start printing before the Dagwood UART
        # mux flips back to the console port, Twister records the dynamic PASS
        # testcases while leaving ELF-pre-scanned ztest entries at status
        # None/"None" inside a passed testsuite. Skip those unpopulated
        # duplicate entries so they are not reported as false failures.
        continue
      if st == "passed":
        rdb_status = "PASS"
        expected = True
        passed += 1
      elif st in ("skipped", "filtered"):
        rdb_status = "SKIP"
        expected = True
        skipped += 1
      else:
        rdb_status = "FAIL"
        expected = False
        failed += 1

      dur = sanitize_duration(
          tc.get("execution_time", 0.0),
          tc_name,
          start_dt=start_dt,
          now_dt=now_dt,
      )

      # "reason" and "log" are only populated on test skips and failures.
      reason = tc.get("reason", "")
      log_text = tc.get("log", "")
      summary = build_summary_html(st, dur, reason, log_text)

      tags = [
          {
              "key": "platform",
              "value": platform
          },
          {
              "key": "board",
              "value": "dagwood"
          },
          {
              "key": "model",
              "value": platform
          },
          {
              "key": "suite",
              "value": suite_name
          },
          {
              "key": "queued_time",
              "value": start_time
          },
          {
              "key": "job_name",
              "value": builder_name
          },
          {
              "key": "buildbucket_builder",
              "value": builder_name
          },
          {
              "key": "image",
              "value": f"dagwood-release-main/{safe_platform}"
          },
          {
              "key": "account_id",
              "value": "1"
          },
      ]
      if bot_id:
        tags.append({"key": "hostname", "value": bot_id})

      tr = {
          "testId": tc_name,
          "resultId": f"tc-{len(test_results)}",
          "status": rdb_status,
          "expected": expected,
          "startTime": start_time,
          "duration": "%.9fs" % dur,
          "tags": tags,
          "testMetadata": {
              "name": tc_name,
              "bugComponent": {
                  "issueTracker": {
                      "componentId": str(EC_BUG_COMPONENT_ID),
                  },
              },
          },
          "summaryHtml": summary,
      }
      if not expected:
        tr["failureReason"] = {
            "primaryErrorMessage":
                truncate_utf8_bytes(reason or log_text or "Test failed")
        }
      test_results.append(tr)

  print(
      f"[*] Parsed {len(test_results)} test cases: {passed} passed, {failed} failed, {skipped} skipped."
  )
  if not test_results or not sink:
    if not sink:
      print("[*] No result_sink found in LUCI_CONTEXT; skipping upload.")
    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "total": len(test_results),
    }

  url = (f"http://{sink['address']}/prpc/luci.resultsink.v1.Sink/"
         "ReportTestResults")
  headers = {
      "Content-Type": "application/json",
      "Accept": "application/json",
      "Authorization": f"ResultSink {sink['auth_token']}",
  }

  chunk_size = 500
  total_reported = 0
  for i in range(0, len(test_results), chunk_size):
    chunk = test_results[i:i + chunk_size]
    try:
      total_reported += _post_result_chunk(url, headers, chunk)
    except urllib.error.HTTPError as e:
      err_body = e.read().decode("utf-8", errors="replace")
      print(f"[!] HTTP Error {e.code} posting to ResultDB ({url}): {err_body}",
            file=sys.stderr)
      if e.code == 400 and len(chunk) > 1:
        # ResultSink validates a ReportTestResults batch atomically: a single
        # invalid entry rejects the entire chunk. Retry individually so only
        # the offending test case is dropped and all valid results are kept.
        print(
            f"[*] Retrying {len(chunk)} test results individually after "
            "HTTP 400...",
            file=sys.stderr,
        )
        for tr in chunk:
          try:
            total_reported += _post_result_chunk(url, headers, [tr])
          except urllib.error.HTTPError as item_err:
            item_body = item_err.read().decode("utf-8", errors="replace")
            print(
                f"[!] Dropping invalid test result {tr.get('testId')!r} "
                f"(HTTP {item_err.code}): {item_body}",
                file=sys.stderr,
            )
          # pylint: disable=broad-exception-caught
          except Exception as item_err:
            print(
                f"[!] Error posting test result {tr.get('testId')!r}: "
                f"{item_err}",
                file=sys.stderr,
            )
    # pylint: disable=broad-exception-caught
    except Exception as e:
      print(f"[!] Error posting to ResultDB ({url}): {e}", file=sys.stderr)

  print(f"[*] Successfully reported {total_reported} test cases to ResultDB.")
  return {
      "passed": passed,
      "failed": failed,
      "skipped": skipped,
      "total": len(test_results),
  }


def main():
  args = parse_args()
  exit_code = 0
  stats = {"passed": 0, "failed": 0, "skipped": 0, "total": 0}
  manifest_commit = None
  repo_revisions = {}

  ctx = get_docker_ssl_context()
  if not ctx:
    print(
        "[!] Error: Docker TLS certs not found in DOCKER_CERT_PATH or "
        "/var/run/docker-certs; cannot connect to Satlab Docker daemon.",
        file=sys.stderr,
    )
    exit_code = 1
  else:
    if not args.skip_update:
      manifest_commit, repo_revisions = fetch_manifest_snapshot(
          args.manifest_commit or MANIFEST_SNAPSHOT_REF)
      if not manifest_commit or not repo_revisions:
        print(
            "[!] Error: Failed to resolve manifest snapshot; aborting test "
            "run instead of running against unpinned workspace revisions.",
            file=sys.stderr,
        )
        exit_code = 1

    if exit_code == 0:
      board_id = resolve_board_id()
      print(f"[*] Target Dagwood board ID: {board_id}")
      start_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
      _cid, exit_code, twister_bytes = run_docker_container(
          args, ctx, board_id, repo_revisions=repo_revisions)
      if twister_bytes:
        stats = report_results_to_resultdb(
            twister_bytes,
            start_time=start_time,
            builder_name=args.builder_name,
        )
        if stats.get("failed", 0) > 0 and exit_code == 0:
          exit_code = 1

  if manifest_commit:
    stats["manifest_commit"] = manifest_commit
  stats["exit_code"] = exit_code

  if args.output_json:
    try:
      with open(args.output_json, "w", encoding="utf-8") as f:
        json.dump(stats, f)
    # pylint: disable=broad-exception-caught
    except Exception as e:
      print(f"[!] Error writing output JSON: {e}", file=sys.stderr)

  sys.exit(exit_code)


if __name__ == "__main__":
  main()
