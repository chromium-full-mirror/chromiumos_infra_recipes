# `test_dagwood_firmware` Recipe

This recipe executes on-device ChromeOS EC firmware tests on **Dagwood**
hardware test fixtures attached to **Satlab** Swarming bots.

[TOC]

## Overview

The `test_dagwood_firmware` recipe orchestrates hardware-in-the-loop (HIL) EC
testing by launching the `ec-builder` Docker container on a Satlab host,
building and flashing Zephyr EC test images onto an attached EC Add-In Card
(AIC) via the Dagwood fixture, and reporting granular Twister test case results
to ResultDB.

### Repository Files

*   [`recipes/test_dagwood_firmware.proto`](../test_dagwood_firmware.proto):
    Defines the `TestDagwoodFirmwareProperties` input protobuf message.
*   [`recipes/test_dagwood_firmware.py`](../test_dagwood_firmware.py):
    Recipe entry point (`RunSteps` and `GenTests`). Wraps test execution with
    ResultDB (`ResultSink`) and surfaces pass/fail/skip counts and Milo links.
*   [`recipes/test_dagwood_firmware.resources/runner.py`](./runner.py):
    Bot-side Python runner executed inside the Satlab Swarming `drone`
    container. Communicates with the Satlab host Docker daemon over mutual TLS
    to run `ec-builder:latest`, stream logs, extract `twister.json`, and upload
    test results to ResultSink.

---

## Architecture & Execution Flow

The recipe supports two LUCI invocation modes controlled by `worker_builder`:

1.  **Orchestrator Mode (`worker_builder` set)**:
    Used by the scheduled nightly GCE builders (`ec-dagwood-{ite,rtk,npcx}-nightly`
    in `pool:ChromeOSTestPlatform`). The orchestrator installs
    `chromiumos/infra/crosfleet/${platform}` via CIPD, acquires an exclusive
    Scheduke/Device Manager lease (`crosfleet dut lease`), triggers
    `worker_builder` (`ec-dagwood-worker`) via Buildbucket pinned strictly to
    the leased DUT's Swarming bot `id`, and always releases that specific lease
    (`crosfleet dut abandon -lease-ids <id>`) in a `finally:` block. This
    prevents CI runs from colliding with active developer `crosfleet dut lease`
    sessions.
2.  **Direct / Worker Mode (`worker_builder` unset)**:
    Used by `ec-dagwood-worker` (and legacy Satlab-scheduled builders) running
    directly on a Satlab Swarming bot.

On Satlab devices, LUCI Swarming tasks execute inside the `drone` container,
while hardware devices and the `ec-builder:latest` image are managed by the
Satlab host's Docker daemon (`192.168.231.1:2376`).

1.  **Docker TLS Connection**:
    `runner.py` loads client TLS certificates from `DOCKER_CERT_PATH` (default
    `/var/run/docker-certs`: `ca.pem`, `cert.pem`, `key.pem`) and connects to
    `https://192.168.231.1:2376`. If TLS certificates are absent, `runner.py`
    fails immediately with `exit_code=1` so misconfigured Satlab drones do not
    silently report a false-green run.
2.  **Container Creation & Hardware Forwarding**:
    `runner.py` extracts the required 24-hex Dagwood serial number from
    `SKYLAB_DUT_ID` (e.g. `dagwood-<24_HEX_SERIAL>`) and creates a privileged
    `ec-builder:latest` container (`POST /containers/create`) with the following
    bind mounts:
    *   `/usr/local/ec-workspaces/<dut_name>:/workspace` (derived from
        `SWARMING_BOT_ID`, falling back to
        `/usr/local/ec-workspaces/dagwood-<24_HEX_SERIAL>:/workspace`): Isolated
        per-bot persistent host workspace storing
        git checkouts (`src/platform/ec`, `src/platform/dagwood`,
        `src/third_party/zephyrproject`, etc.), Python `.venv`, Coreboot SDK
        toolchain cache (`.cache/coreboot-sdk`), and `twister-out/` outputs so
        concurrent builders on a multi-board Satlab do not collide.
        > **Note:** On ChromeOS/Satlab, `/usr/local` (backed by
        > `/mnt/stateful_partition/dev_image`) is mounted with `exec`
        > permissions. Avoid placing the workspace directly under
        > `/mnt/stateful_partition/...`, which is mounted `noexec` and prevents
        > executing `./dagwood`, `.venv` binaries, and toolchain compilers.
    *   `/dev:/dev`, `/dev/shm:/dev/shm`, and `/run/udev:/run/udev:ro` (with
        `NetworkMode: "host"`): Makes all host device nodes (including
        `/dev/bus/usb/*` and `/dev/ttyACM*`), shared `/dev/shm/dagwood-dfu.lock`
        DFU locks, and `udev` netlink hotplug events visible inside the
        container so `libusb` detects when the Dagwood fixture disconnects and
        re-enumerates across USB DFU firmware updates.
3.  **Manifest Snapshot Resolution, Repository Sync & Test Execution**:
    Unless `--skip-update` is passed, `runner.py` resolves the
    `chromiumos/manifest` `refs/heads/snapshot` commit (or `--manifest-commit`),
    reports it to Buildbucket to populate the **Commit:** field on the LUCI
    Build Overview page, and syncs the `/workspace` repositories to their
    revisions in `snapshot.xml`:
    *   `src/platform/ec`
    *   `src/platform/dagwood`
    *   `src/third_party/zephyrproject`
    *   `src/third_party/pigweed`
    *   `src/third_party/u-boot`
    *   `src/third_party/chromiumos-overlay`

    Inside the container, it then updates the Dagwood fixture firmware over USB
    DFU if `DW_VERSION` changed and runs `./dagwood` scoped to `--board-id`:
    ```bash
    cd /workspace/src/platform/dagwood && ./build_from_chroot.py -f --flasher dfu --board-id <24_HEX_SERIAL> && \
    cd /workspace/src/platform/ec && ./dagwood --board-id <24_HEX_SERIAL> -p <platform> [-T <test_path>...] [-s <test_scenario>...] [<extra_args>...]
    ```
    When `extra_args` includes `--sram` (or `-r`) without an explicit `-t` /
    `--tag` filter or `-e flash_required` / `--exclude-tag=flash_required`
    opt-out, `runner.py` passes `-e flash_required` to the primary SRAM pass,
    runs a second pass without `--sram` using
    `-t flash_required -O /workspace/src/platform/ec/twister-out-flash` (even
    if the SRAM pass reported test failures), and merges its non-filtered suites
    into the primary `twister.json` (replacing only `filtered` entries and
    deduplicating `skipped` entries) so tests that must boot from flash still
    execute nightly. `extra_args` is restricted to an explicit allowlist of
    flags (`-r`/`--sram`, `-b`/`--build-only`, `-v`/`--verbose`, `-n`/`--no-clean`,
    `-c`/`--clobber-output`, `--no-shadow`, `--no-upload-cros-rdb`, `-t`/`--tag`,
    `-e`/`--exclude-tag`, `--retry-failed` up to 5, and `-x`/`--extra-args`
    limited to `CONFIG_*` and non-`sram-only` `SNIPPET` when `--sram` is not
    set).

    `runner.py` attaches to `/containers/{id}/logs?stdout=1&stderr=1&follow=1`,
    demultiplexes Docker's 8-byte framed stdout/stderr stream in real time, and
    waits for container completion via `POST /containers/{id}/wait`.
4.  **Artifact Extraction & Cleanup**:
    Before deleting the container (`DELETE /containers/{id}?force=1`),
    `runner.py` fetches `/workspace/src/platform/ec/twister-out/twister.json`
    (and `/workspace/src/platform/ec/twister-out-flash/twister.json` when the
    flash pass runs) via the Docker archive API
    (`GET /containers/{id}/archive`).
5.  **ResultDB Reporting**:
    `runner.py` parses `twister.json` and reports each Zephyr `ztest` testcase
    to `ResultSink` (`luci.resultsink.v1.Sink/ReportTestResults`):
    *   **Test ID**: `<testcase_identifier>` directly from Twister (e.g.,
        `aic.i2c.test_i2c_basic`), without a `chromeos.ec.` or platform prefix,
        matching other Zephyr/EC Twister results in ResultDB/Testhaus.
    *   **Status**: `PASS`, `FAIL`, or `SKIP` (for `skipped`/`filtered`).
    *   **Tags**: `platform` (e.g., `realtek/rts5912`) and `suite` (e.g.,
        `aic.i2c`).
    *   **Bug Component**: IssueTracker component ID `167114`.
    *   **Summary & Failure Reason**: Includes Twister `reason` and escaped
        console `log` output on failures and skips.

---

## Input Properties

Configured via `TestDagwoodFirmwareProperties` in
[`test_dagwood_firmware.proto`](../test_dagwood_firmware.proto):

| Property | Type | Description | Default |
| :--- | :--- | :--- | :--- |
| `platform` | `repeated string` | Target EC platform passed via `-p` to `./dagwood`. Restricted to a single supported Dagwood target matching `ALLOWED_PLATFORMS` (`"realtek/rts5912"`, `"npcx9/npcx9m7f"`, or `"it8xxx2/it82002aw"`). | `["realtek/rts5912"]` |
| `test_path` | `repeated string` | Test directories relative to `src/platform/ec` passed via `-T` (e.g., `"zephyr/test/ec-aic"`). If both `test_path` and `test_scenario` are empty, all available tests for the platform are run. | `[]` |
| `test_scenario` | `repeated string` | Specific Twister test scenarios/suites passed via `-s` (e.g., `"aic.i2c"`). | `[]` |
| `extra_args` | `repeated string` | Allowlisted arguments forwarded to `./dagwood` (e.g., `"--sram"`, `"-b"`). Passing `--sram` or `-r` triggers a second `flash_required` pass unless `-t`/`--tag` or `-e flash_required` is set; see [Execution Flow](#architecture--execution-flow) for the full allowlist. | `[]` |
| `skip_update` | `bool` | Skip updating git repositories (`--update`) on container startup. | `false` |
| `skip_dagwood_firmware_update` | `bool` | Skip building and updating the Dagwood fixture firmware via USB DFU prior to running EC AIC tests. | `false` |
| `builder_name` | `string` | Optional builder name override reported to ResultDB/Testhaus (used when `ec-dagwood-worker` is invoked by a nightly orchestrator). | current builder |
| `worker_builder` | `string` | When set, runs the recipe in orchestrator mode and triggers this Satlab worker builder (e.g., `"ec-dagwood-worker"`) pinned to the leased DUT's Swarming bot `id`. | `""` |
| `lease_pool` | `string` | Scheduke/UFS pool passed to `crosfleet dut lease -pool` in orchestrator mode. | `"ec-dagwood"` |
| `lease_board` | `string` | Board passed to `crosfleet dut lease -board` in orchestrator mode. | `"dagwood"` |
| `lease_model` | `string` | Model passed to `crosfleet dut lease -model` in orchestrator mode (e.g., `"it82002aw"`, `"rts5912"`, `"npcx9m7f"`). | `""` |
| `lease_minutes` | `int32` | Scheduke lease duration in minutes in orchestrator mode. | `120` |
| `crosfleet_cipd_ref` | `string` | CIPD version/ref of `chromiumos/infra/crosfleet/${platform}` installed in orchestrator mode. | `"prod"` |

### Example JSON Properties

```json
{
  "platform": ["realtek/rts5912"],
  "test_path": ["zephyr/test/ec-aic"],
  "test_scenario": ["aic.i2c"],
  "extra_args": ["--sram"]
}
```

---

## Satlab Host Prerequisites

Before running this recipe against a Satlab bot:

1.  **Deploy and Persist the `ec-builder:latest` Docker image** onto the Satlab host
    (see `src/platform/ec/docker/README.md`):
    ```bash
    # Using the deployment script:
    ./src/platform/ec/docker/deploy_satlab.py <satlab-host>

    # Or manually loading and configuring reboot persistence:
    docker save ec-builder:latest | gzip -1 | ssh <satlab-host> /usr/local/bin/docker load
    ssh <satlab-host> docker create --name ec-builder-keepalive --label "skip.while.pruning.docker.system=yes" ec-builder:latest
    ```
2.  **Verify `/usr/local/ec-workspace`** exists on the Satlab host (or allow
    `ec-builder` to populate it on first run).
3.  **Hardware Connection**: Ensure the Dagwood fixture (USB VID:PID
    `18d1:5214`) and target EC AIC are connected to the Satlab host.

---

## Development & Testing

### Running Recipe Unit Tests

From the `infra/recipes` directory:

```bash
# Run recipe unit tests
./recipes.py test run --filter test_dagwood_firmware

# Run runner.py unit tests
vpython3 recipes/test_dagwood_firmware.resources/runner_test.py -v

# Train expectation files and update generated docs (README.recipes.md)
./recipes.py test train --filter test_dagwood_firmware
```

If `cipd` (`depot_tools`) is not on your `PATH`, prepend the checkout's
`depot_tools`:

```bash
PATH="$(realpath ../../src/chromium/depot_tools):$PATH" \
  ./recipes.py test run --filter test_dagwood_firmware
```

### Testing with `led`

You can test local recipe modifications using `led` against one of the
`ec-dagwood-*-nightly` builders (orchestrator mode) or `ec-dagwood-worker`
(direct Satlab mode).

> **Note:** On gLinux workstations, `/usr/bin/led` is an unrelated system binary
> that shadows `depot_tools/led` if `depot_tools` appears after `/usr/bin` in
> `PATH` (failing with `led.go:257] No output specified, --fs_spool_path argument
> is required`). Prepend `depot_tools` to `PATH` before running the `led`
> pipeline.

```bash
export PATH="$(realpath ../../src/chromium/depot_tools):$PATH"

# Test orchestrator mode (leases via Scheduke and dispatches ec-dagwood-worker):
led get-builder chromeos/test_runner:ec-dagwood-ite-nightly | \
  led edit -p 'lease_minutes=15' | \
  led edit-recipe-bundle | \
  led launch

# Or test worker mode directly on a specific Satlab bot:
led get-builder chromeos/test_runner:ec-dagwood-worker | \
  led edit -d label-model=it82002aw \
           -p 'platform=["it8xxx2/it82002aw"]' \
           -p 'extra_args=["--sram"]' | \
  led edit-recipe-bundle | \
  led launch
```

*   **Milo Build Overview**: `https://ci.chromium.org/ui/b/<BUILD_ID>`
*   **All Test Results**:
    `https://ci.chromium.org/ui/b/<BUILD_ID>/test-results?q=ExactID%3A*`
    *(Note: The LUCI Milo Test Results tab defaults to filtering by "Unexpected
    only"; use the `?q=ExactID%3A*` query or the `Milo Test Results (All)` step
    link to view passing test cases as well.)*
