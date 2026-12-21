# Copyright 2020 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Recipe that builds and tests firmware.

This recipe lives on its own because it is agnostic of ChromeOS build targets.
This recipe should only be used for ToT firmware builds and build_legacy_fw
(which is not deprecated) should be used for branch firmware builds. It is
also acceptable to use for short-lived EC branches. There is DANGER that
there could be unexpected interactions between unbranched recipes and branched
cros_build_api calls. You are on your own if you attempt to use this recipe on
a branch, and that branch should be as short-lived as possible.
"""

import collections
import contextlib
import dataclasses
import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from google.protobuf import json_format
from google.protobuf.json_format import MessageToDict
from google.protobuf import struct_pb2
from google.protobuf import timestamp_pb2

import PB.chromiumos.common as common_pb2
from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb2
from PB.go.chromium.org.luci.buildbucket.proto import common as bb_common_pb2
from PB.go.chromium.org.luci.lucictx import sections as sections_pb2
from PB.recipe_engine import result as result_pb2
from PB.chromite.api.firmware import BuildAllFirmwareRequest, FirmwareTarget
from PB.chromite.api.firmware import FirmwareArtifactInfo
from PB.chromite.api.firmware import TestAllFirmwareRequest, TestAllFirmwareResponse
from PB.chromiumos.builder_config import BuilderConfig, BuilderConfigs
from PB.chromiumos.build_report import BuildReport
from PB.recipes.chromeos.build_firmware import BuildFirmwareProperties
from recipe_engine import config_types
from recipe_engine import post_process
from recipe_engine import recipe_api
from recipe_engine import recipe_test_api
from recipe_engine.recipe_api import StepFailure
from RECIPE_MODULES.chromeos.cros_artifacts.api import UploadedArtifacts

DEPS = [
    'depot_tools/gsutil',
    'recipe_engine/bcid_reporter',
    'recipe_engine/context',
    'recipe_engine/buildbucket',
    'recipe_engine/cv',
    'recipe_engine/file',
    'recipe_engine/json',
    'recipe_engine/path',
    'recipe_engine/properties',
    'recipe_engine/raw_io',
    'recipe_engine/resultdb',
    'recipe_engine/step',
    'recipe_engine/time',
    'analysis_service',
    'build_menu',
    'build_reporting',
    'cros_artifacts',
    'cros_build_api',
    'cros_infra_config',
    'cros_release',
    'cros_sdk',
    'cros_source',
    'cros_version',
    'deferrals',
    'easy',
    'failures',
    'firmware_config',
    'firmware_pointers',
    'mutable_output',
    'signing',
    'signing_utils',
    'src_state',
    'test_util',
]


# Matches milestone firmware branches such as firmware-R158-16868.3.B.
_MILESTONE_BRANCH_RE = re.compile(r'^firmware-R\d+-\d+(?:\.\d+)*\.B$')

PROPERTIES = BuildFirmwareProperties

_COVERAGE_BUILDER_DIRS = {
    common_pb2.PLATFORM_ZEPHYR: ('src', 'platform', 'ec', 'zephyr'),
    common_pb2.PLATFORM_AP: ('src', 'platform', 'rules_cros_firmware', 'ap'),
}

# Firmware locations whose non-CQ sharded builds produce per-shard artifact
# bundles that coordinator shard 0 merges and publishes. Test-only locations
# such as PLATFORM_RENODE stay on the lightweight coordinator path.
_BUNDLE_MERGE_LOCATIONS = frozenset({
    common_pb2.PLATFORM_ZEPHYR,
    common_pb2.PLATFORM_AP,
})

# Checkout-relative paths for AP Depthcharge UI RO-interop reporting.
_AP_UI_RESULTS_RELATIVE_PATH = (
    'src/platform/rules_cros_firmware/ap/ui_rointerop_results.json')
_AP_UI_RESULTDB_UPLOADER = (
    'src/platform/rules_cros_firmware/ap/ui_rointerop_to_resultdb.py')

# Cap warning lines and per-line length stored in the worker output property so
# Buildbucket stays far below its 1 MiB property limit on multi-board shards.
_MAX_UI_WARNING_LINES_PER_SHARD = 200
_MAX_UI_WARNING_LINE_CHARS = 300


@dataclasses.dataclass(frozen=True)
class _UiRointeropSummary:
  """Aggregated Depthcharge UI RO-interop counts and sample warning lines.

  Attributes:
    passed: Number of passing checks.
    failed: Total number of failing checks.
    skipped: Number of skipped checks.
    self_failed: Number of failing candidate/self checks.
    shipped_ro_failed: Number of failing shipped-RO checks.
    warnings: Single-line failure descriptions for Milo logs.
    omitted_warnings: Additional failure lines omitted by the per-shard cap.
  """

  passed: int = 0
  failed: int = 0
  skipped: int = 0
  self_failed: int = 0
  shipped_ro_failed: int = 0
  warnings: Tuple[str, ...] = ()
  omitted_warnings: int = 0

  def to_property_dict(self) -> Dict[str, Any]:
    """Serializes this summary for Buildbucket output properties."""
    return {
        'passed': self.passed,
        'failed': self.failed,
        'skipped': self.skipped,
        'self_failed': self.self_failed,
        'shipped_ro_failed': self.shipped_ro_failed,
        'warnings': list(self.warnings),
        'omitted_warnings': self.omitted_warnings,
    }


def _safe_int(value: Any) -> int:
  """Converts numeric JSON values to ``int``, returning ``0`` otherwise."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return 0
  return int(value)


def _summarize_ui_rointerop_report(report: Any) -> _UiRointeropSummary:
  """Extracts aggregate counts and concise warning lines from a UI report.

  Args:
    report: Parsed JSON object produced by ``ui_rointerop.py``.

  Returns:
    Compact ``_UiRointeropSummary`` suitable for output properties and logs.
  """
  if not isinstance(report, Mapping):
    return _UiRointeropSummary()
  raw_counts = report.get('counts')
  count_by_metric: Mapping[str, Any] = (
      raw_counts if isinstance(raw_counts, Mapping) else {})
  raw_results = report.get('results')
  entries: Sequence[Any] = raw_results if isinstance(raw_results, list) else ()
  warning_lines: List[str] = []
  for entry in entries:
    if not isinstance(entry, Mapping) or entry.get('status') != 'FAIL':
      continue
    label = (
        f"{entry.get('target', 'unknown')}/{entry.get('model', 'unknown')} "
        f"{entry.get('check_name', 'unknown')}")
    detail = ' '.join(str(entry.get('summary') or 'failed').split())
    raw_error_lines = entry.get('error_lines')
    if isinstance(raw_error_lines, list) and raw_error_lines:
      first_error = ' '.join(str(raw_error_lines[0]).split())
      if first_error and first_error != detail:
        detail = f'{detail} | {first_error}'
    line = f'{label}: {detail}'
    warning_lines.append(line[:_MAX_UI_WARNING_LINE_CHARS])
  omitted_warnings = max(0,
                         len(warning_lines) - _MAX_UI_WARNING_LINES_PER_SHARD)
  return _UiRointeropSummary(
      passed=_safe_int(count_by_metric.get('passed', 0)),
      failed=_safe_int(count_by_metric.get('failed', 0)),
      skipped=_safe_int(count_by_metric.get('skipped', 0)),
      self_failed=_safe_int(count_by_metric.get('self_failed', 0)),
      shipped_ro_failed=_safe_int(count_by_metric.get('shipped_ro_failed', 0)),
      warnings=tuple(warning_lines[:_MAX_UI_WARNING_LINES_PER_SHARD]),
      omitted_warnings=omitted_warnings,
  )


def _format_ui_warning_log(summary: _UiRointeropSummary) -> str:
  """Formats warning lines and truncation notice for a Milo step log.

  Args:
    summary: Aggregated or per-shard UI RO-interop summary.

  Returns:
    Newline-joined warning log string.
  """
  lines = list(summary.warnings)
  if summary.omitted_warnings > 0:
    lines.append(
        f'... (+{summary.omitted_warnings} more; see Test Results tab)')
  return '\n'.join(lines)


def _format_ui_rointerop_warning_line(
    summary: _UiRointeropSummary,
    resultdb_uploaded: bool = True,
) -> str:
  """Formats a one-line Buildbucket summary banner for UI mismatches.

  Args:
    summary: Aggregated or per-shard UI RO-interop summary.
    resultdb_uploaded: False when ResultDB upload failed on this build.

  Returns:
    Markdown-friendly warning line for Buildbucket ``summary_markdown``.
  """
  pointer = ('See Test Results tab or UI RO-interop warnings log.'
             if resultdb_uploaded else
             'ResultDB upload failed; see Upload AP Firmware UI test results '
             'warnings log.')
  return (
      f'WARNING: UI RO-interop had {summary.failed} mismatches '
      f'({summary.self_failed} self, {summary.shipped_ro_failed} shipped-ro; '
      f'{summary.passed} passed, {summary.skipped} skipped). {pointer}')


def _aggregate_ui_rointerop_summaries(
    completed_build_by_id: Mapping[int, build_pb2.Build],
) -> Optional[_UiRointeropSummary]:
  """Aggregates per-shard UI RO-interop summaries across worker builds.

  Args:
    completed_build_by_id: Completed shard builds keyed by Buildbucket ID.

  Returns:
    Combined ``_UiRointeropSummary`` across shards that reported UI results, or
    ``None`` if no shard published ``ui_rointerop_summary``.
  """
  count_by_metric: Dict[str, int] = {
      'passed': 0,
      'failed': 0,
      'skipped': 0,
      'self_failed': 0,
      'shipped_ro_failed': 0,
      'omitted_warnings': 0,
  }
  warnings: List[str] = []
  found_any = False
  for build_message in sorted(completed_build_by_id.values(),
                              key=lambda build: build.id):
    output_properties = MessageToDict(build_message.output.properties)
    raw_summary = output_properties.get('ui_rointerop_summary')
    if not isinstance(raw_summary, dict):
      continue
    found_any = True
    for metric_name in count_by_metric:
      count_by_metric[metric_name] += _safe_int(raw_summary.get(metric_name, 0))
    raw_warnings = raw_summary.get('warnings')
    if isinstance(raw_warnings, list):
      warnings.extend(str(item) for item in raw_warnings)
  if not found_any:
    return None
  return _UiRointeropSummary(
      passed=count_by_metric['passed'],
      failed=count_by_metric['failed'],
      skipped=count_by_metric['skipped'],
      self_failed=count_by_metric['self_failed'],
      shipped_ro_failed=count_by_metric['shipped_ro_failed'],
      warnings=tuple(warnings),
      omitted_warnings=count_by_metric['omitted_warnings'],
  )


def UploadTestResults(
    api: recipe_api.RecipeApi,
    location: int,
    builder_name: str,
) -> str:
  """Uploads firmware test results to ResultDB for supported build locations.

  Args:
    api: Recipe API object.
    location: ``common_pb2.FwLocation`` enum value for this build.
    builder_name: Buildbucket builder name attached as a ResultDB variant.

  Returns:
    Non-empty warning banner for ``summary_markdown`` when AP UI RO-interop
    checks recorded mismatches; otherwise ``''``.
  """
  if location == common_pb2.PLATFORM_ZEPHYR:
    cros_src_path = api.cros_source.workspace_path
    with api.step.nest('Upload EC Firmware test results') as pres:
      for test_results in api.file.glob_paths(
          'twister dirs', cros_src_path,
          'src/platform/ec/twister-out*/twister.json', test_data=[
              'src/platform/ec/twister-out-host/twister.json',
              'src/platform/ec/twister-out-llvm/twister.json'
          ]):
        try:
          rdb_cmd = [
              'vpython3',
              cros_src_path / 'src/platform/ec/util/zephyr_to_resultdb.py',
              '--result=' + str(test_results), '--upload=True'
          ]
          base_variant = {'builder_name': builder_name}
          api.step('run', api.resultdb.wrap(rdb_cmd, base_variant=base_variant))

        except StepFailure:
          pres.status = api.step.FAILURE
          pres.step_text = 'Failed to upload test results'

  elif location == common_pb2.PLATFORM_RENODE:
    cros_src_path = api.cros_source.workspace_path
    with api.step.nest('Upload Renode Firmware test results') as pres:
      for test_results in api.file.glob_paths(
          'renode results', cros_src_path, 'src/platform/ec/test_results.json'):
        try:
          rdb_cmd = [
              'vpython3', cros_src_path /
              'src/platform/ec/util/run_device_tests_to_resultdb.py',
              '--result=' + str(test_results), '--upload'
          ]
          base_variant = {'builder_name': builder_name}
          api.step('run', api.resultdb.wrap(rdb_cmd, base_variant=base_variant))

        except StepFailure:
          pres.status = api.step.FAILURE
          pres.step_text = 'Failed to upload test results'

  elif location == common_pb2.PLATFORM_AP:
    cros_src_path = api.cros_source.workspace_path
    with api.step.nest('Upload AP Firmware UI test results') as presentation:
      for test_results in api.file.glob_paths('ui rointerop results',
                                              cros_src_path,
                                              _AP_UI_RESULTS_RELATIVE_PATH):
        try:
          report = api.file.read_json(
              'read ui rointerop results',
              test_results,
              test_data={
                  'counts': {},
                  'results': []
              },
          )
        except StepFailure:
          presentation.status = api.step.FAILURE
          presentation.step_text = 'Failed to read UI test results'
          return ''
        summary = _summarize_ui_rointerop_report(report)
        api.easy.set_properties_step(
            'output ui rointerop summary',
            ui_rointerop_summary=summary.to_property_dict())
        upload_failed = False
        try:
          resultdb_command = [
              'vpython3',
              cros_src_path / _AP_UI_RESULTDB_UPLOADER,
              '--results',
              str(test_results),
              '--upload',
          ]
          base_variant = {'builder_name': builder_name}
          api.step(
              'run',
              api.resultdb.wrap(resultdb_command, base_variant=base_variant))
        except StepFailure:
          upload_failed = True
          presentation.status = api.step.FAILURE
          presentation.step_text = 'Failed to upload test results'

        if summary.failed > 0:
          presentation.logs['warnings'] = _format_ui_warning_log(summary)
          if not upload_failed:
            presentation.status = api.step.WARNING
            presentation.step_text = (
                f'UI RO-interop warnings: {summary.failed} failed '
                f'({summary.self_failed} self, '
                f'{summary.shipped_ro_failed} shipped-ro), '
                f'{summary.passed} passed, {summary.skipped} skipped')
          return _format_ui_rointerop_warning_line(
              summary, resultdb_uploaded=not upload_failed)
        if not upload_failed:
          presentation.step_text = (f'UI RO-interop: {summary.passed} passed, '
                                    f'{summary.skipped} skipped')
  return ''


def CreateContainers(api, config):
  with api.step.nest('Create test containers') as pres:
    try:
      if not (api.cros_infra_config.should_run(
          config.build.install_packages.run_spec) and
              api.build_menu.container_version):
        pres.step_text = 'Skipping due to missing builder configs.'
        return

      env_info = api.build_menu.setup_sysroot_and_determine_relevance()

      packages = env_info.packages

      api.build_menu.bootstrap_sysroot(config)
      if api.build_menu.install_packages(config=config, packages=packages):
        api.build_menu.create_containers(config)

    except StepFailure as e:
      pres.status = api.step.WARNING
      pres.step_text = 'Failed to create containers: ' + str(e)


def _extract_coverage_artifacts(completed_builds):
  results = []
  for b in completed_builds.values():
    if 'artifacts' not in b.output.properties:
      continue
    artifacts = b.output.properties['artifacts']
    gs_bucket = artifacts['gs_bucket'] if 'gs_bucket' in artifacts else None
    gs_path = artifacts['gs_path'] if 'gs_path' in artifacts else None
    if gs_bucket and gs_path:
      results.append((gs_bucket, gs_path, b.id))
  return results


def _parse_trailing_json_object(stdout: str) -> Dict[str, Any]:
  """Extracts the trailing JSON object from stdout preceded by log lines.

  Handles both single-line JSON (AP merge_shards) and indented multi-line
  JSON after non-JSON log lines (Zephyr merge_shards).

  Args:
    stdout: Raw stdout text captured from `merge coverage shards`.

  Returns:
    Parsed trailing JSON object dict, or an empty dict if no valid trailing
    JSON object is present.
  """
  text = stdout.rstrip()
  if not text.endswith('}'):
    return {}
  decoder = json.JSONDecoder()
  idx = text.rfind('{')
  while idx != -1:
    try:
      obj, end = decoder.raw_decode(text, idx)
    except ValueError:
      pass
    else:
      if end == len(text):
        return obj
    idx = text.rfind('{', 0, idx)
  return {}


def _extract_shard_bundle_entries(
    completed_builds: Mapping[int, build_pb2.Build],
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
  """Extracts per-shard GCS artifact manifests and binary size metrics.

  Args:
    completed_builds: Mapping of Buildbucket build ID to completed child shard
      `Build` protos returned by `api.buildbucket.collect_builds`.

  Returns:
    A 3-tuple `(entries, missing_ids, binary_sizes)` where `entries` holds
    per-shard artifact descriptors (`build_id`, `gs_bucket`, `gs_path`, and
    non-empty `files_by_artifact`), `missing_ids` lists string build IDs whose
    shard outputs lacked usable artifacts, and `binary_sizes` merges integer or
    float binary size metrics across shards.
  """
  entries: List[Dict[str, Any]] = []
  missing_ids: List[str] = []
  binary_sizes: Dict[str, Any] = {}
  for build_msg in sorted(completed_builds.values(), key=lambda msg: msg.id):
    props = MessageToDict(build_msg.output.properties)
    sizes = props.get('binary_sizes')
    if isinstance(sizes, dict):
      for metric_name, metric_val in sizes.items():
        if isinstance(metric_val, float) and metric_val.is_integer():
          binary_sizes[metric_name] = int(metric_val)
        else:
          binary_sizes[metric_name] = metric_val
    artifacts = props.get('artifacts') or {}
    gs_bucket = artifacts.get('gs_bucket')
    gs_path = artifacts.get('gs_path')
    raw_fba = artifacts.get('files_by_artifact')
    cleaned_fba: Dict[str, List[str]] = {}
    if isinstance(raw_fba, dict):
      for artifact_type, rel_paths in raw_fba.items():
        if not isinstance(rel_paths, list):
          continue
        filtered_paths = [rel_path for rel_path in rel_paths if rel_path != '.']
        if filtered_paths:
          cleaned_fba[artifact_type] = filtered_paths
    if not (gs_bucket and gs_path and cleaned_fba):
      missing_ids.append(str(build_msg.id))
      continue
    entries.append({
        'build_id': build_msg.id,
        'gs_bucket': gs_bucket,
        'gs_path': gs_path,
        'files_by_artifact': cleaned_fba,
    })
  return entries, missing_ids, binary_sizes


def _merge_and_upload_shard_bundles(
    api: recipe_api.RecipeApi,
    config: BuilderConfig,
    shard_entries: Sequence[Mapping[str, Any]],
    binary_sizes: Mapping[str, Any],
    firmware_targets: Sequence[FirmwareTarget],
) -> Tuple[Optional[UploadedArtifacts], Optional[config_types.Path]]:
  """Downloads worker-shard bundles, merges them, and uploads on shard 0.

  Args:
    api: Recipe API object.
    config: Builder configuration for the shard 0 orchestrator build.
    shard_entries: Per-shard artifact descriptors returned by
      `_extract_shard_bundle_entries`.
    binary_sizes: Merged binary size metrics across worker shards.
    firmware_targets: Target firmware build targets to pass to
      `api.build_menu.upload_artifacts`.

  Returns:
    Tuple `(uploaded_artifacts, artifact_dir)` returned by
    `api.build_menu.upload_artifacts`.
  """
  shards_root = api.path.mkdtemp(prefix='firmware_shards_')
  merge_specs: List[Dict[str, Any]] = []
  merged_files: Dict[str, List[str]] = collections.defaultdict(list)
  seen_by_type: Dict[str, set] = collections.defaultdict(set)
  gsutil_timeout_seconds = 15 * 60
  max_retries = 3
  with api.step.nest('download shard artifacts'):
    for entry in shard_entries:
      build_id = entry['build_id']
      shard_dir = shards_root / f'shard_{build_id}'
      api.file.ensure_directory(f'mkdir shard {build_id}', shard_dir)
      src_uri = f"gs://{entry['gs_bucket']}/{entry['gs_path']}"
      for retries in range(max_retries):
        try:
          api.gsutil(
              [
                  'rsync',
                  '-r',
                  '-x',
                  r'(^metadata/|.*\.attestation$)',
                  src_uri,
                  shard_dir,
              ],
              name=f'download shard {build_id}',
              multithreaded=True,
              timeout=gsutil_timeout_seconds,
          )
          break
        except StepFailure as ex:
          if ex.had_timeout and retries < max_retries - 1:
            continue
          raise
      merge_specs.append({
          'build_id': build_id,
          'shard_dir': str(shard_dir),
          'files_by_artifact': entry['files_by_artifact'],
      })
      for atype, rel_paths in entry['files_by_artifact'].items():
        for rel_path in rel_paths:
          if rel_path not in seen_by_type[atype]:
            seen_by_type[atype].add(rel_path)
            merged_files[atype].append(rel_path)

  def _merge_shard_bundles(
      chroot: common_pb2.Chroot,
      sysroot: common_pb2.ArtifactsByService.Sysroot,
      artifacts_info: common_pb2.ArtifactsByService,
      outpath: config_types.Path,
      test_data: Any,
      build_targets: Optional[Sequence[FirmwareTarget]],
  ) -> Dict[str, List[str]]:
    del chroot, sysroot, artifacts_info, test_data, build_targets
    spec = {'output_dir': str(outpath), 'shards': merge_specs}
    api.step(
        'merge firmware shard bundles',
        [
            'vpython3',
            '-u',
            api.resource('merge_firmware_shards.py'),
            '--input-json',
            api.json.input(spec),
        ],
    )
    for rel_paths in merged_files.values():
      for rel_path in rel_paths:
        api.path.mock_add_file(
            api.path.abspath(api.path.join(outpath, rel_path)))
    return dict(merged_files)

  if binary_sizes:
    api.easy.set_properties_step(binary_sizes=binary_sizes,
                                 step_name='output binary sizes')
  return api.build_menu.upload_artifacts(
      config=config,
      private_bundle_func=_merge_shard_bundles,
      report_to_spike=config.artifacts.attestation_eligible,
      use_file_paths=True,
      build_targets=firmware_targets,
      upload_coverage=False,
  )


def _get_commit(
    api: recipe_api.RecipeApi,
    properties: BuildFirmwareProperties,
) -> bb_common_pb2.GitilesCommit:
  """Return the GitilesCommit to configure the builder with.

  Release branch builders set `gitiles_commit` (with `ref` and no `id`) as a
  static builder property in `cr-buildbucket.cfg` to specify which manifest
  branch to check out. Default to `src_state.gitiles_commit` (from Buildbucket),
  but if `properties.gitiles_commit` is set and `src_state.gitiles_commit` is
  missing an `id` or has a different `ref`, use `properties.gitiles_commit`.
  """
  if not properties.HasField('gitiles_commit'):
    return api.src_state.gitiles_commit
  if not api.src_state.gitiles_commit.id:
    return properties.gitiles_commit
  if api.src_state.gitiles_commit.ref != properties.gitiles_commit.ref:
    return properties.gitiles_commit
  # `src_state.gitiles_commit` has a pinned commit `id` on the same `ref`,
  # whereas `properties.gitiles_commit` from builder config only sets `ref`.
  return api.src_state.gitiles_commit


def RunSteps(api, properties):
  with api.mutable_output.wrap(), contextlib.ExitStack() as stack:
    start_time = api.time.utcnow()
    commit = _get_commit(api, properties)
    shard_count = properties.shard_count
    shard_index = properties.shard_index
    skip_build = (not properties.code_coverage and
                  properties.toolchain == 'host/gnu')
    is_worker_shard = shard_count > 1 and bool(shard_index)
    is_merge_coordinator = False
    ui_warning_line = ''
    config = None
    shard_entries: List[Dict[str, Any]] = []
    shard_binary_sizes: Dict[str, Any] = {}
    if shard_count > 1 and properties.bump_version:
      step_result = api.step('guard bump_version', cmd=None)
      step_result.presentation.status = api.step.FAILURE
      step_result.presentation.step_text = 'bump_version is not supported with shard_count > 1'
      raise api.step.StepFailure(
          'bump_version is not supported with shard_count > 1')

    if shard_count > 1 and not shard_index:
      legacy_coord = properties.code_coverage or api.cv.active or skip_build
      if not legacy_coord:
        config = stack.enter_context(
            api.build_menu.configure_builder(commit=commit, disable_sdk=True))
      with api.step.nest('schedule and wait for shards') as pres, (
          api.build_menu.configure_builder(commit=commit, disable_sdk=True)
          if legacy_coord else contextlib.nullcontext(config)) as config:

        location = properties.firmware_location or config.general.firmware_location
        if properties.code_coverage and location not in _COVERAGE_BUILDER_DIRS:
          raise api.step.StepFailure(
              'firmware_builder: coverage is only supported for '
              'PLATFORM_ZEPHYR and PLATFORM_AP')

        requests = []
        builder = api.buildbucket.build.builder.builder
        bucket = api.buildbucket.build.builder.bucket
        gitiles_commit = (
            api.src_state.gitiles_commit
            if api.src_state.gitiles_commit.ref else None)

        child_builder = properties.shard_builder_name
        if not child_builder:
          if builder.endswith('-orchestrator'):
            child_builder = builder[:-len('-orchestrator')]
            if bucket == 'cq' and not child_builder.endswith('-cq'):
              child_builder = f'{child_builder}-cq'
          else:
            child_builder = builder

        shard_tags = api.buildbucket.tags(
            parent_buildbucket_id=str(api.buildbucket.build.id),
            **{
                'hide-in-gerrit': 'true',
                'hide-test-results-in-gerrit': 'true',
            },
        )

        for i in range(1, shard_count + 1):
          props = dict(api.cv.props_for_child_build)
          props.update(api.cros_infra_config.props_for_child_build)
          props.update(
              MessageToDict(properties, preserving_proto_field_name=True))
          # Do not forward `properties.gitiles_commit` (which only has a branch
          # ref without a commit id); child shards receive the resolved commit
          # id via `gitiles_commit` on the Buildbucket schedule request below.
          props.pop('gitiles_commit', None)

          props['shard_index'] = i
          props['shard_count'] = shard_count
          props.pop('shard_builder_name', None)
          requests.append(
              api.buildbucket.schedule_request(
                  bucket=bucket,
                  builder=child_builder,
                  properties=props,
                  tags=shard_tags,
                  gerrit_changes=api.buildbucket.build.input.gerrit_changes,
                  gitiles_commit=gitiles_commit,
                  as_shadow_if_parent_is_led=True,
                  led_inherit_parent=True,
              ))

        builds = api.buildbucket.schedule(requests, include_sub_invs=False)

        # Wait for them and collect outputs
        merge_bundles = (not legacy_coord and
                         config.id.type != BuilderConfig.Id.CQ and
                         location in _BUNDLE_MERGE_LOCATIONS)
        needs_merge = properties.code_coverage or merge_bundles
        margin = 30 * 60 if needs_merge else 5 * 60
        collect_timeout = (
            max(
                60,
                int(api.context.deadline.soft_deadline - api.time.time()) -
                margin,
            ) if api.context.deadline.soft_deadline else 3600 * 4)
        completed_builds = api.buildbucket.collect_builds(
            [b.id for b in builds],
            step_name='collect shard builds',
            timeout=collect_timeout,
        )
        sub_invs = api.resultdb.invocation_ids([
            b.infra.resultdb.invocation
            for b in completed_builds.values()
            if b.infra.resultdb.invocation
        ])
        if api.resultdb.enabled and sub_invs:
          try:
            api.resultdb.include_invocations(
                sub_invs,
                step_name='include sub resultdb invocations',
            )
          except StepFailure:
            api.step.active_result.presentation.status = api.step.WARNING

        failed_ids = []
        for b in completed_builds.values():
          if b.status != bb_common_pb2.SUCCESS:
            failed_ids.append(str(b.id))

        coverage_line = ''
        if properties.code_coverage:
          # Setup workspace to use cros_sdk
          with api.build_menu.setup_workspace(), api.cros_sdk.cleanup_context():
            chromiumos_sdk_version = _read_chromiumos_sdk_pin(api, properties)

            fw_rel = _COVERAGE_BUILDER_DIRS[location]
            with api.step.nest('download shard coverage'):
              shards_dir = api.src_state.workspace_path.joinpath(
                  *fw_rel, 'shards')
              api.file.ensure_directory('create shards dir', shards_dir)
              for gs_bucket, gs_path, build_id in _extract_coverage_artifacts(
                  completed_builds):
                api.gsutil.download(
                    gs_bucket,
                    f'{gs_path}/coverage.tbz2',
                    shards_dir.joinpath(f'{build_id}_coverage.tbz2'),
                    name=f'download shard {build_id}',
                )

            api.cros_sdk.create_chroot(
                version=config.general.sdk_cache_version,
                sdk_version=chromiumos_sdk_version,
            )
            chroot_fw_dir = '/mnt/host/source/' + '/'.join(fw_rel)
            cmd = [
                f'{chroot_fw_dir}/firmware_builder.py',
                'merge-shards',
                '--merge-dir',
                f'{chroot_fw_dir}/shards',
            ]
            step_result = api.cros_sdk.run(
                'merge coverage shards',
                cmd,
                stdout=api.raw_io.output_text(add_output_log=True),
            )

            coverage_summary = {}
            if step_result.stdout:
              parsed_output = _parse_trailing_json_object(step_result.stdout)
              metrics = parsed_output.get('metrics')
              metrics_list = (
                  metrics.get('value') if isinstance(metrics, dict) else None)
              if isinstance(metrics_list, list):
                coverage_summary = {
                    metric['name']: {
                        'coverage_percent': metric.get('coveragePercent', 0),
                        'covered_lines': metric.get('coveredLines', 0),
                        'total_lines': metric.get('totalLines', 0),
                    } for metric in metrics_list if isinstance(metric, dict) and
                    isinstance(metric.get('name'), str) and metric['name']
                }

            if coverage_summary:
              primary = (
                  coverage_summary.get('ALL_MERGED') or
                  coverage_summary.get('ALL_FILTERED') or
                  next(iter(coverage_summary.values())))
              coverage_line = (
                  f"Line coverage: {primary['coverage_percent']}% "
                  f"({primary['covered_lines']}/{primary['total_lines']})")
              step_prop = api.easy.set_properties_step(
                  'output coverage summary', coverage_summary=coverage_summary)
              step_prop.presentation.step_text = coverage_line

              with api.failures.ignore_exceptions():
                req = TestAllFirmwareRequest(
                    firmware_location=location,
                    code_coverage=True,
                )
                resp = TestAllFirmwareResponse()
                for name, entry in coverage_summary.items():
                  metric = resp.metrics.value.add()
                  metric.name = name
                  metric.coverage_percent = float(entry['coverage_percent'])
                  metric.covered_lines = int(entry['covered_lines'])
                  metric.total_lines = int(entry['total_lines'])
                if api.analysis_service.can_publish_event(req, resp):
                  req_time = timestamp_pb2.Timestamp()
                  req_time.FromDatetime(api.time.utcnow())
                  resp_time = timestamp_pb2.Timestamp()
                  resp_time.FromDatetime(api.time.utcnow())
                  api.analysis_service.publish_event(req, resp, req_time,
                                                     resp_time, step_result)

            api.build_menu.upload_artifacts(
                config=config,
                report_to_spike=api.cros_infra_config.config.artifacts
                .attestation_eligible,
                use_file_paths=True,
                build_targets=[
                    FirmwareTarget(name=bt.name)
                    for bt in properties.build_targets
                ],
                upload_coverage=True,
            )

        try:
          ui_summary = _aggregate_ui_rointerop_summaries(completed_builds)
          if ui_summary and ui_summary.failed > 0:
            warning_step = api.step('UI RO-interop warnings', cmd=None)
            warning_step.presentation.status = api.step.WARNING
            warning_step.presentation.step_text = (
                f'{ui_summary.failed} failed '
                f'({ui_summary.self_failed} self, '
                f'{ui_summary.shipped_ro_failed} shipped-ro), '
                f'{ui_summary.passed} passed, '
                f'{ui_summary.skipped} skipped')
            warning_step.presentation.logs['warnings'] = _format_ui_warning_log(
                ui_summary)
            ui_warning_line = _format_ui_rointerop_warning_line(ui_summary)

          if failed_ids:
            pres.step_text = f'{len(failed_ids)} shards failed.'
            pres.status = api.step.FAILURE
            raise api.step.StepFailure(f"shards failed: {','.join(failed_ids)}")

          if merge_bundles:
            shard_entries, missing_ids, shard_binary_sizes = (
                _extract_shard_bundle_entries(completed_builds))
            if missing_ids:
              pres.step_text = f'{len(missing_ids)} shards missing artifacts.'
              pres.status = api.step.FAILURE
              raise api.step.StepFailure(
                  f"shards missing artifacts: {','.join(missing_ids)}")
            is_merge_coordinator = True

          summary_lines = [f'All {shard_count} shards succeeded.']
          if coverage_line:
            summary_lines.append(coverage_line)
          if ui_warning_line:
            summary_lines.append(ui_warning_line)
            pres.status = api.step.WARNING
          summary_markdown = '\n\n'.join(summary_lines)
          pres.step_text = summary_lines[-1]
        finally:
          if not is_merge_coordinator:
            snapshot_sha = api.src_state.gitiles_commit.id
            if snapshot_sha:
              api.easy.set_properties_step(got_revision=snapshot_sha,
                                           step_name='output got_revision')
      if not is_merge_coordinator:
        return result_pb2.RawResult(
            status=bb_common_pb2.SUCCESS,
            summary_markdown=summary_markdown,
        )

    with api.failures.ignore_exceptions():
      with api.step.nest('checking attestation eligibility') as pres:
        # Config determines whether to report artifacts.
        if (api.cros_infra_config.config.artifacts.attestation_eligible and
            not is_worker_shard):
          api.bcid_reporter.report_stage('start')
          pres.step_text = f'{api.cros_infra_config.config.id.name} is attestation eligible'
        else:
          pres.step_text = f'{api.cros_infra_config.config.id.name} NOT attestation eligible'
    with (contextlib.nullcontext(config) if is_merge_coordinator else
          api.build_menu.configure_builder(commit=commit)) as config, \
        api.build_menu.setup_workspace():
      is_staging = api.cros_infra_config.is_staging
      if properties.bump_version:
        api.cros_version.bump_version(dry_run=is_staging)
        api.cros_release.create_buildspec(
            dry_run=is_staging, gs_location=properties.buildspec_gs_path)
      if not is_merge_coordinator:
        chromiumos_sdk_version = _read_chromiumos_sdk_pin(api, properties)
        api.build_menu.setup_chroot(sdk_version=chromiumos_sdk_version)
        api.cros_sdk.run('set ccache limit', ['ccache', '-M', '50G'])
        if is_worker_shard:
          use_flags = list(config.build.use_flags) + [
              common_pb2.UseFlag(flag=f'shard_index_{properties.shard_index}'),
              common_pb2.UseFlag(flag=f'shard_count_{properties.shard_count}'),
          ]
          api.cros_sdk.set_use_flags(use_flags)

      service = api.cros_build_api.FirmwareService
      chroot = api.cros_sdk.chroot
      location = properties.firmware_location or config.general.firmware_location

      with api.failures.ignore_exceptions():
        if (api.cros_infra_config.config.artifacts.attestation_eligible and
            not is_worker_shard):
          api.bcid_reporter.report_stage('compile')
      firmware_targets = [
          FirmwareTarget(name=bt.name) for bt in properties.build_targets
      ]
      build = api.buildbucket.build

      def _upload_artifacts(
          ignore_failure: bool = False,
      ) -> Tuple[Optional[UploadedArtifacts], Optional[config_types.Path]]:
        artifacts_info = None
        if is_worker_shard:
          artifacts_info = common_pb2.ArtifactsByService()
          artifacts_info.CopyFrom(config.artifacts.artifacts_info)
          for _, service_info in artifacts_info.ListFields():
            for output_artifact in getattr(service_info, 'output_artifacts',
                                           ()):
              output_artifact.ClearField('gs_locations')
        try:
          return api.build_menu.upload_artifacts(
              config=config,
              artifacts_info=artifacts_info,
              report_to_spike=(
                  api.cros_infra_config.config.artifacts.attestation_eligible
                  and not is_worker_shard),
              use_file_paths=True,
              build_targets=firmware_targets,
              upload_coverage=(properties.shard_count <= 1),
          )
        except StepFailure as e:
          if ignore_failure:
            # Log upload failure but preserve the build/test exception.
            step_result = api.step('Upload artifacts failed (ignored)',
                                   cmd=None)
            step_result.presentation.status = api.step.WARNING
            step_result.presentation.step_text = "Upload failed on top of build/test failure"
            return None, None
          raise e

      # Inject shard arguments through the USE environment variable,
      # which safely propagates through the cros_sdk chroot boundary natively.
      use_env = {}
      if is_worker_shard:
        use_env['USE'] = (f'%(USE)s shard_index_{properties.shard_index} '
                          f'shard_count_{properties.shard_count}')

      try:
        with api.context(env=use_env):
          if not skip_build and not is_merge_coordinator:
            try:
              response = service.BuildAllFirmware(
                  BuildAllFirmwareRequest(
                      firmware_location=location,
                      chroot=chroot,
                      code_coverage=properties.code_coverage,
                      firmware_targets=firmware_targets,
                      avb_enabled=properties.avb_enabled,
                  ),
                  name='build firmware',
              )
            except StepFailure as e:
              _upload_artifacts(ignore_failure=True)
              raise e

            binary_sizes = {}
            if response.metrics and response.metrics.value:
              for fw_metric in response.metrics.value:
                region_prefix = ''
                if fw_metric.platform_name:
                  region_prefix += fw_metric.platform_name + '_'
                if fw_metric.target_name:
                  region_prefix += fw_metric.target_name + '_'
                for fw_section in fw_metric.fw_section:
                  if fw_section.track_on_gerrit:
                    if fw_section.used:
                      binary_sizes[region_prefix +
                                   fw_section.region] = fw_section.used
                    if fw_section.total:
                      binary_sizes[region_prefix + fw_section.region +
                                   '.budget'] = fw_section.total

            if binary_sizes:
              api.easy.set_properties_step(binary_sizes=binary_sizes,
                                           step_name='output binary sizes')
          snapshot_sha = api.src_state.gitiles_commit.id
          api.easy.set_properties_step(got_revision=snapshot_sha,
                                       step_name='output got_revision')

          if not is_merge_coordinator:
            try:
              service.TestAllFirmware(
                  TestAllFirmwareRequest(firmware_location=location,
                                         chroot=chroot,
                                         code_coverage=properties.code_coverage,
                                         firmware_targets=firmware_targets,
                                         avb_enabled=properties.avb_enabled,
                                         toolchain=properties.toolchain),
                  name='test firmware')
            except StepFailure as e:
              if not skip_build:
                _upload_artifacts(ignore_failure=True)
              UploadTestResults(api, location, build.builder.builder)
              raise e

        if is_merge_coordinator:
          uploaded_artifacts, artifact_dir = _merge_and_upload_shard_bundles(
              api, config, shard_entries, shard_binary_sizes, firmware_targets)
        elif not skip_build:
          uploaded_artifacts, artifact_dir = _upload_artifacts()
      finally:
        if is_worker_shard:
          api.cros_sdk.set_use_flags(config.build.use_flags)
      if not skip_build and not is_worker_shard:
        published = collections.defaultdict(list)
        if uploaded_artifacts and uploaded_artifacts.published:
          published.update(uploaded_artifacts.published)

        # Read metadata jsonpb
        metadata_by_name = {}
        if uploaded_artifacts:
          with api.step.nest('reading metadata') as step:
            step.logs['debug'] = ''
            for metadata_path in uploaded_artifacts.files_by_artifact.get(
                'FIRMWARE_TARBALL_INFO', []):
              if metadata_path.startswith('configs/'):
                continue
              # The real artifact_dir will be something like /b/s/w/ir/x/w/rc/artifactsp9n8vgbe
              metadata_path = api.path.abspath(
                  api.path.join(artifact_dir, metadata_path))
              if api.path.exists(metadata_path):
                step.logs['debug'] += f'Reading proto from {metadata_path}\n'
                metadata = api.file.read_proto(
                    'read fw metadata',
                    metadata_path,
                    FirmwareArtifactInfo,
                    'JSONPB',
                )
                for obj in metadata.objects:
                  which = obj.WhichOneof('firmware_object_info')
                  info = (
                      obj.config_info
                      if which == 'config_info' else obj.tarball_info)
                  step.logs[
                      'debug'] += f'metadata_by_name[{obj.file_name}]={info}\n'
                  metadata_by_name[obj.file_name] = info
              else:
                step.logs['debug'] += f'{metadata_path} does not exist\n'

        # Publish firmware tarballs by board. Artifact type FIRMWARE_TARBALL
        # gets written to
        # gs://firmware-image-archive/{board}/{build.builder.builder}/{version}/artifact.
        # Boardless tarballs are written under _shared/.
        # FIRMWARE_TARBALL_INFO and FIRMWARE_TOKEN_DATABASE remain in
        # chromeos-image-archive only.

        if not api.cv.active and uploaded_artifacts:
          targets_by_board: Dict[str, Dict[str, List[str]]] = {}
          pointer_publish_bucket = ''
          pointer_publish_builder_name = ''
          pointer_platform_version = ''
          with api.step.nest('publish artifacts by board') as step:
            # Go through all the files, and group by board.
            artifacts_by_board = collections.defaultdict(
                lambda: collections.defaultdict(list))
            for artifact_name in uploaded_artifacts.files_by_artifact.get(
                'FIRMWARE_TARBALL', []):
              file_metadata = metadata_by_name.get(artifact_name)
              if file_metadata and file_metadata.board:
                for board in file_metadata.board:
                  artifacts_by_board[board]['FIRMWARE_TARBALL'].append(
                      artifact_name)
              else:
                artifacts_by_board[None]['FIRMWARE_TARBALL'].append(
                    artifact_name)

            version = api.cros_version.version
            publish_builder_name = build.builder.builder
            if publish_builder_name.endswith('-branch'):
              publish_builder_name = publish_builder_name[:-len('-branch')]
            for mid in ('-gcc-', '-llvm-'):
              publish_builder_name = publish_builder_name.replace(mid, '-')
            gsutil_timeout_seconds = 15 * 60
            publish_bucket = 'firmware-image-archive'
            if api.build_menu.is_staging:
              publish_bucket = 'staging-chromeos-image-archive'
            pointer_publish_bucket = publish_bucket
            pointer_publish_builder_name = publish_builder_name
            pointer_platform_version = version.platform_version
            for (board, artifacts) in artifacts_by_board.items():
              if board:
                publish_loc = f'{publish_bucket}/{board}/{publish_builder_name}/{version.platform_version}'
                link_name = f'gs publish dir: {board}'
              else:
                publish_loc = f'{publish_bucket}/_shared/{publish_builder_name}/{version.platform_version}'
                link_name = 'gs publish dir: _shared'
              link_value = (
                  'https://console.cloud.google.com/storage/browser/%s' %
                  publish_loc)
              upload_uri = 'gs://%s/%s' % (uploaded_artifacts.gs_bucket,
                                           uploaded_artifacts.gs_path)
              step.links[link_name] = link_value
              for (aname, files) in artifacts.items():
                files = [x for x in files if x != '.']
                if files:
                  publish_uri = 'gs://' + publish_loc
                  if not publish_uri.endswith('/'):
                    publish_uri += '/'
                  dir_to_files = collections.defaultdict(list)
                  for path in files:
                    path_dir = os.path.dirname(path)
                    if path_dir:
                      path_dir += '/'
                    dir_to_files[path_dir].append(path)
                  for publish_loc_suffix, files_in_group in dir_to_files.items(
                  ):
                    cmd = ['cp', '-r']
                    cmd += [
                        '%s/%s' % (upload_uri, path) for path in files_in_group
                    ]
                    cmd.append(publish_uri + publish_loc_suffix)
                    max_retries = 3
                    for retries in range(max_retries):
                      try:
                        api.gsutil(cmd, multithreaded=True,
                                   timeout=gsutil_timeout_seconds)
                        break
                      except StepFailure as ex:
                        if ex.had_timeout and retries < max_retries - 1:
                          continue
                        raise
                  published[aname].append({
                      'gs_location': publish_loc,
                      'files': files
                  })
              if board:
                tarball_names = [
                    name for name in artifacts.get('FIRMWARE_TARBALL', ())
                    if name != '.'
                ]
                if tarball_names:
                  targets_by_board[board] = (
                      api.firmware_pointers.extract_targets_from_tarballs(
                          tarball_names,
                          avb_enabled=properties.avb_enabled,
                          include_ec=not properties.avb_enabled,
                      ))

        with api.failures.ignore_exceptions():
          if api.cros_infra_config.config.artifacts.attestation_eligible:
            api.bcid_reporter.report_stage('upload-complete')

        # Invoke signing if applies.
        if _invoke_signing_for_current_build(build.builder.builder,
                                             uploaded_artifacts, properties):
          requests = []
          sign_image_props = MessageToDict(properties.sign_image_properties,
                                           preserving_proto_field_name=True)
          bucket = 'staging' if api.build_menu.is_staging else 'release'
          builder = 'staging-sign-image' if api.build_menu.is_staging else 'sign-image'

          # Legacy signing requests:
          with api.step.nest('schedule legacy signing build') as pres:
            pres.step_text = '\n'.join([
                f'builder_name={build.builder.builder}',
                f'signing_allowed_builder_names={properties.signing_allowed_builder_names}',
                f'sign_image_properties={properties.sign_image_properties}',
                f'uploaded_artifacts={uploaded_artifacts}',
            ])
            for artifact_name in uploaded_artifacts.files_by_artifact[
                'FIRMWARE_TARBALL']:
              archive = 'gs://%s/%s/%s' % (uploaded_artifacts.gs_bucket,
                                           uploaded_artifacts.gs_path,
                                           artifact_name)
              sign_image_props['archive'] = archive
              requests.append(
                  api.buildbucket.schedule_request(bucket=bucket,
                                                   builder=builder,
                                                   properties=sign_image_props))

            api.buildbucket.schedule(requests)

        # Publish tar files to pubsub.
        branch = api.src_state.gitiles_commit.ref.removeprefix('refs/heads/')
        if (not api.cv.active and
            not build.builder.builder.endswith('-postsubmit') and
            branch not in ('snapshot', 'staging-snapshot', 'main') and
            not _MILESTONE_BRANCH_RE.match(branch)):
          with api.step.nest('sending pub/sub notifications') as step:
            step.logs['debug'] = ''
            api.build_reporting.set_build_type(BuildReport.BUILD_TYPE_FIRMWARE,
                                               None)
            bcs_version = api.cros_version.version
            step.logs['uploaded_artifacts'] = str(uploaded_artifacts)
            step.logs[
                'debug'] += 'Checking uploaded_artifacts for FIRMWARE_TARBALL_INFO\n'
            if published:
              for atype, dests in published.items():
                step.logs['debug'] += f'published: {atype}:{dests}\n'
                for loc in dests:
                  for file in loc['files']:
                    metadata = metadata_by_name.get(file)
                    step.logs[
                        'debug'] += f'{file} was published to {loc["gs_location"]} metadata={metadata}\n'
                    if metadata:
                      for board in metadata.board:
                        step.logs['debug'] += f'Pub/sub {file} for {board}\n'
                        api.build_reporting.reset_build_report(board)
                        build_report = api.build_reporting.merged_build_report
                        step_info = build_report.steps.info[
                            api.build_reporting.step_as_str(
                                BuildReport.StepDetails.STEP_OVERALL)]
                        step_info.order = 1
                        step_info.status = BuildReport.StepDetails.STATUS_SUCCESS
                        step_info.runtime.begin.FromDatetime(start_time)
                        step_info.runtime.end.FromDatetime(api.time.utcnow())
                        build_report.status.value = BuildReport.BuildStatus.SUCCESS
                        build_config = build_report.config
                        build_config.branch.name = branch
                        new_ver = build_config.versions.add()
                        new_ver.kind = BuildReport.BuildConfig.VERSION_KIND_MILESTONE
                        new_ver.value = str(bcs_version.milestone)
                        new_ver = build_config.versions.add()
                        new_ver.kind = BuildReport.BuildConfig.VERSION_KIND_PLATFORM
                        new_ver.value = bcs_version.platform_version
                        gs_bucket, gs_path = loc['gs_location'].split('/', 1)
                        api.build_reporting.publish_build_artifacts(
                            UploadedArtifacts(gs_bucket, gs_path,
                                              {atype: [file]}), artifact_dir,
                            force_publish=metadata.publish_to_goldeneye)

        # CQ runs should not write to the database or advance GCS pointers.
        if not api.cv.active and uploaded_artifacts:
          with api.deferrals.raise_exceptions_at_end():
            with api.deferrals.defer_exceptions():
              api.firmware_config.publish(uploaded_artifacts, artifact_dir,
                                          metadata_by_name, start_time)
            if not api.src_state.gerrit_changes:
              with api.deferrals.defer_exceptions():
                api.firmware_pointers.publish(
                    pointer_publish_bucket,
                    pointer_publish_builder_name,
                    pointer_platform_version,
                    targets_by_board,
                )

      if not is_merge_coordinator:
        ui_warning_line = UploadTestResults(api, location,
                                            build.builder.builder)

      CreateContainers(api, config)

      api.easy.set_properties_step(
          suite_scheduling=str(properties.set_suite_scheduling and
                               not is_staging and not is_worker_shard))
      if ui_warning_line:
        return result_pb2.RawResult(
            status=bb_common_pb2.SUCCESS,
            summary_markdown=ui_warning_line,
        )


def _read_chromiumos_sdk_pin(api, properties):
  if properties.chromiumos_sdk_pin_file:
    with api.step.nest('read chromiumos-sdk pin'):
      filepath = api.src_state.workspace_path.joinpath(
          properties.chromiumos_sdk_pin_file)
      return api.file.read_text('read {}'.format(filepath), filepath).strip()
  return None


def _invoke_signing_for_current_build(builder_name, uploaded_artifacts,
                                      properties):
  """
  Whether signing for current build should be invoked.

  Args:
    builder_name (str): Current builder name.
    uploaded_artifacts (UploadedArtifacts): Uploaded artifacts.
    properties (BuildFirmwareProperties): Build firmware properties for current build.

  Returns:
    (bool): True if signing should be invoked. False otherwise.
  """
  valid_builder = builder_name in properties.signing_allowed_builder_names and properties.sign_image_properties
  artifact_upload_succeeded = uploaded_artifacts and len(uploaded_artifacts) > 2
  return valid_builder and artifact_upload_succeeded


def _check_shard_collect_timeout(check: Any, steps: Mapping[str, Any],
                                 expected_timeout: int) -> None:
  """Verifies `collect shard builds.wait` received `expected_timeout`."""
  step = steps['schedule and wait for shards.collect shard builds.wait']
  check(step.timeout == expected_timeout)


def _check_board_publish_destinations(
    check: Any, steps: Mapping[str, Any],
    expected_destinations: Sequence[str]) -> None:
  """Verifies board publish `gsutil cp` steps target `expected_destinations`."""
  destinations = sorted(
      step.cmd[-1]
      for step_name, step in steps.items()
      if step_name.startswith('publish artifacts by board.gsutil cp'))
  check(destinations == sorted(expected_destinations))


def _check_build_use_flags(check: Any, steps: Mapping[str, Any],
                           expected_flags: str) -> None:
  """Verifies `build firmware` receives `expected_flags` in `USE`."""
  use_value = steps['build firmware.call build API script'].env.get('USE', '')
  check(expected_flags in use_value)


def _check_artifacts_files(
    check: Any, steps: Mapping[str, Any],
    expected_files_by_artifact: Mapping[str, Sequence[str]]) -> None:
  """Verifies `artifacts.files_by_artifact` matches expected paths."""
  build_properties = post_process.GetBuildProperties(steps)
  if check('artifacts' in build_properties):
    actual_files_by_artifact = (
        build_properties['artifacts']['files_by_artifact'])
    check(actual_files_by_artifact == expected_files_by_artifact)


def GenTests(api):

  ZEPHYR_ARTIFACTS = '''{
  "artifacts": {
    "artifacts": [
      {
        "artifactType": 31,
        "location": 2,
        "paths": [
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/firmware_metadata.jsonpb"
          }
        ]
      },
      {
        "artifactType": 30,
        "location": 2,
        "paths": [
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/brox.EC.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/brox.EC_elf.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/karis.EC.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/karis.EC_elf.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/screebo.EC.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/screebo.EC_elf.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/brox/firmware_from_source.tar.bz2"
          },
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/rex/firmware_from_source.tar.bz2"
          }
        ]
      },
      {
        "artifactType": 55,
        "location": 2,
        "paths": [
          {
            "location": 2,
            "path": "[CLEANUP]/artifacts_tmp_1/tokens.bin"
          }
        ]
      }
    ]
  }
}'''
  ZEPHYR_METADATA = FirmwareArtifactInfo(objects=[
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox.EC.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox.EC_elf.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='karis.EC.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['rex'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='karis.EC_elf.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['rex'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='screebo.EC.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['rex'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='screebo.EC_elf.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['rex'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox/firmware_from_source.tar.bz2',
          tarball_info=FirmwareArtifactInfo.TarballInfo(type='EC',
                                                        board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='rex/firmware_from_source.tar.bz2',
          tarball_info=FirmwareArtifactInfo.TarballInfo(type='EC',
                                                        board=['rex'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='tokens.bin',
          token_info=FirmwareArtifactInfo.TokenDatabaseInfo(type='EC')),
  ])
  BROX_ZEPHYR_METADATA = FirmwareArtifactInfo(objects=[
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox.EC.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox.EC_elf.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox/firmware_from_source.tar.bz2',
          tarball_info=FirmwareArtifactInfo.TarballInfo(type='EC',
                                                        board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='tokens.bin',
          token_info=FirmwareArtifactInfo.TokenDatabaseInfo(type='EC')),
  ])
  BROX_ZEPHYR_ARTIFACTS = api.json.dumps({
      'artifacts': {
          'artifacts': [
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL_INFO,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location':
                          common_pb2.Path.OUTSIDE,
                      'path':
                          '[CLEANUP]/artifacts_tmp_1/firmware_metadata.jsonpb',
                  }],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{obj.file_name}',
                  }
                            for obj in BROX_ZEPHYR_METADATA.objects
                            if obj.HasField('tarball_info')],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TOKEN_DATABASE,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': '[CLEANUP]/artifacts_tmp_1/tokens.bin',
                  }],
              },
          ],
      },
  })

  # An EC tarball can be shared by several boards, as bloonchipper is by nine.
  ZEPHYR_SHARED_METADATA = FirmwareArtifactInfo()
  ZEPHYR_SHARED_METADATA.CopyFrom(ZEPHYR_METADATA)
  # objects[2] is karis.EC.tar.bz2.
  ZEPHYR_SHARED_METADATA.objects[2].tarball_info.board.append('fatcat')

  ZEPHYR_CONFIG_PATHS = [
      'firmware_metadata.jsonpb',
      'configs/brox/ec-ro.config',
      'configs/brox/ec-rw.config',
      'configs/brox/components.json',
      'configs/karis/ec-ro.config',
      'configs/karis/ec-rw.config',
      'configs/screebo/ec.config',
  ]
  ZEPHYR_CONFIG_ARTIFACTS = api.json.dumps({
      'artifacts': {
          'artifacts': [
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL_INFO,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{name}',
                  } for name in ZEPHYR_CONFIG_PATHS],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{obj.file_name}',
                  }
                            for obj in ZEPHYR_METADATA.objects
                            if obj.HasField('tarball_info')],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TOKEN_DATABASE,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': '[CLEANUP]/artifacts_tmp_1/tokens.bin',
                  }],
              },
          ],
      },
  })

  # An AP build uploads the image and exported configs of each target, and the
  # source and the logs of each baseboard.
  AP_TARBALLS = {
      'grogu.1234.56.0.tar.bz2': 'skywalker',
      'penghu.1234.56.0.tar.bz2': 'atria',
      'atria/firmware_from_source.tar.bz2': 'atria',
      'atria/ebuild_logs.tar.xz': 'atria',
  }
  AP_CONFIG_PATHS = [
      'firmware_metadata.jsonpb',
      'configs/grogu/coreboot.config',
      'configs/grogu/depthcharge.config',
      'configs/grogu/libpayload.config',
      'configs/penghu/coreboot.config',
      'configs/penghu/depthcharge.config',
      'configs/penghu/libpayload.config',
  ]
  AP_ARTIFACTS = api.json.dumps({
      'artifacts': {
          'artifacts': [
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL_INFO,
                  'location':
                      common_pb2.PLATFORM_AP,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{name}',
                  } for name in AP_CONFIG_PATHS],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL,
                  'location':
                      common_pb2.PLATFORM_AP,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{name}',
                  } for name in AP_TARBALLS],
              },
          ],
      },
  })
  AP_METADATA = FirmwareArtifactInfo(objects=[
      FirmwareArtifactInfo.ObjectInfo(
          file_name=name, tarball_info=FirmwareArtifactInfo.TarballInfo(
              type='MAIN', board=[board]))
      for name, board in AP_TARBALLS.items()
  ])
  AP_BUILDER_CONFIGS = json_format.ParseDict(
      {
          'builderConfigs': [{
              'artifacts': {
                  'artifactsGsBucket': 'chromeos-image-archive',
                  'artifactsInfo': {
                      'firmware': {
                          'outputArtifacts': [{
                              'artifactTypes': [
                                  'FIRMWARE_TARBALL',
                                  'FIRMWARE_TARBALL_INFO',
                              ],
                          }],
                      },
                  },
              },
              'general': {
                  'firmwareLocation': 'PLATFORM_AP',
              },
              'id': {
                  'bucket': 'postsubmit',
                  'name': 'firmware-ap-postsubmit',
                  'type': 'POSTSUBMIT',
              },
          }],
      }, BuilderConfigs())

  def get_signing_image_props_for_test(is_staging=False):
    """
    Get SignImageProperties for test.

    Args:
      is_staging (bool): Whether properties need for staging.

    Returns:
      (dict): SignImageProperties object as dict for testing.
    """
    return {
        'image_type': 13,
        'channel': 0,
        'keyset': 'test-keyset',
        'signer_type': 2 if is_staging else 1,
        'allow_non_release_signer_bucket': True,
        'gsc_instructions': {
            'target': 1,
        },
    }

  def test(name, *args, **kwargs):
    version_str = kwargs.pop('version', 'R99-1234.56.0')
    version = api.cros_version.workspace_version(version_str)
    status = kwargs.pop('status', 'SUCCESS')
    kwargs.setdefault('builder', 'fw-ec-postsubmit')
    kwargs.setdefault('input_properties', {'firmware_location': 1})
    build = api.test_util.test_child_build(None, **kwargs).build
    return api.test(name, build, version, *args, status=status)

  yield test(
      'fw-coverage-fails-non-zephyr',
      builder='fw-ec-cq',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_EC,
          'code_coverage': True,
          'shard_count': 2,
          'shard_index': 0,
      },
      status='FAILURE',
  )

  yield test(
      'postsubmit',
      api.post_check(post_process.DoesNotRun, 'snoop: report_stage'),
  )

  yield test('cq', api.post_check(post_process.DoesNotRun,
                                  'snoop: report_stage'), cq=True, dry_run=True,
             builder='fw-ec-cq')

  yield test(
      'firmware-zephyr-cq',
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      # CQ runs should not send pub/sub.
      api.post_check(
          post_process.DoesNotRun,
          'sending pub/sub notifications.publish artifacts to pubsub'),
      # CQ runs should not write to the database or advance GCS pointers.
      api.post_check(post_process.DoesNotRun, 'publish target configs'),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      cq=True,
      dry_run=True,
      builder='firmware-zephyr-cq',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'bump_version': False,
          'set_suite_scheduling': True,
          'avb_enabled': True,
          'toolchain': 'host/llvm',
      })

  yield test(
      'firmware-zephyr-gcc-cq',
      api.post_check(post_process.DoesNotRun, 'build firmware'),
      api.post_check(post_process.DoesNotRun, 'upload artifacts'),
      api.post_check(post_process.MustRun, 'test firmware'),
      api.post_check(post_process.MustRun, 'Upload EC Firmware test results'),
      api.post_process(post_process.DropExpectation), cq=True, dry_run=True,
      builder='firmware-zephyr-cq', input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'bump_version': False,
          'set_suite_scheduling': True,
          'avb_enabled': True,
          'toolchain': 'host/gnu',
      })

  def zephyr_postsubmit(name, *args, metadata=ZEPHYR_METADATA, **kwargs):
    """A zephyr postsubmit build that uploads the EC tarballs and configs."""
    kwargs.setdefault('builder', 'firmware-zephyr-postsubmit')
    return test(
        name,
        api.cros_build_api.set_api_return(
            'upload artifacts.call artifacts service', 'ArtifactsService/Get',
            '{}'),
        api.cros_build_api.set_api_return(
            'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
            ZEPHYR_CONFIG_ARTIFACTS),
        api.path.files_exist(api.path.cleanup_dir /
                             'artifacts_tmp_1/firmware_metadata.jsonpb'),
        api.step_data('reading metadata.read fw metadata',
                      api.file.read_proto(metadata)), *args, input_properties={
                          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
                          'bump_version': False,
                          'set_suite_scheduling': True,
                          'avb_enabled': False,
                          'toolchain': 'host/llvm',
                      }, **kwargs)

  yield zephyr_postsubmit(
      'firmware-zephyr-llvm-postsubmit',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.ParseDict(
              {
                  'builderConfigs': [{
                      'artifacts': {
                          'artifactsGsBucket': 'chromeos-image-archive',
                          'artifactsInfo': {
                              'firmware': {
                                  'outputArtifacts': [{
                                      'artifactTypes': [
                                          'FIRMWARE_TARBALL',
                                          'FIRMWARE_TARBALL_INFO',
                                          'FIRMWARE_TOKEN_DATABASE',
                                      ],
                                  }],
                              },
                          },
                      },
                      'general': {
                          'firmwareLocation': 'PLATFORM_ZEPHYR',
                      },
                      'id': {
                          'bucket': 'postsubmit',
                          'name': 'firmware-zephyr-llvm-postsubmit',
                          'type': 'POSTSUBMIT',
                      },
                  }],
              }, BuilderConfigs()),
          step_name='checking attestation eligibility'),
      api.post_check(
          post_process.StepCommandContains,
          'publish artifacts by board.gsutil cp',
          [
              'gs://firmware-image-archive/brox/firmware-zephyr-postsubmit/1234.56.0/'
          ],
      ),
      api.post_process(post_process.DropExpectation),
      builder='firmware-zephyr-llvm-postsubmit',
  )

  yield zephyr_postsubmit(
      'firmware-zephyr-postsubmit',
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      # Exported RO/RW/singleimage configs and components are published per board.
      # karis is shared by rex and fatcat, so it has a row for each.
      api
      .post_check(post_process.LogContains, 'publish target configs', 'input', [
          '"database": "build_metadata"',
          '"platform": "brox"',
          '"platform": "rex"',
          '"platform": "fatcat"',
          '"target": "brox"',
          '"target": "karis"',
          '"target": "screebo"',
          '"ec-ro": "[CLEANUP]/artifacts_tmp_1/configs/brox/ec-ro.config"',
          '"ec-rw": "[CLEANUP]/artifacts_tmp_1/configs/brox/ec-rw.config"',
          '"components_path": "[CLEANUP]/artifacts_tmp_1/configs/brox/components.json"',
          '"ec": "[CLEANUP]/artifacts_tmp_1/configs/screebo/ec.config"',
      ]),
      api.post_check(post_process.LogDoesNotContain, 'publish target configs',
                     'input', ['EC_elf']),
      metadata=ZEPHYR_SHARED_METADATA,
  )

  yield zephyr_postsubmit(
      'firmware-zephyr-postsubmit-staging',
      api.post_check(post_process.LogContains, 'publish target configs',
                     'input', ['"database": "build_metadata_staging"']),
      api.post_check(post_process.LogContains, 'publish firmware pointers',
                     'input', ['"bucket": "staging-chromeos-image-archive"']),
      bucket='staging',
  )

  yield test(
      'firmware-ap-postsubmit',
      api.cros_infra_config.override_builder_configs_test_data(
          AP_BUILDER_CONFIGS, step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          AP_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(AP_METADATA)),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      # Exported coreboot, depthcharge, and libpayload configs are published.
      api
      .post_check(post_process.LogContains, 'publish target configs', 'input', [
          '"platform": "skywalker"',
          '"platform": "atria"',
          '"target": "grogu"',
          '"target": "penghu"',
          '"coreboot": "[CLEANUP]/artifacts_tmp_1/configs/grogu/coreboot.config"',
          '"depthcharge": "[CLEANUP]/artifacts_tmp_1/configs/grogu/depthcharge.config"',
          '"libpayload": "[CLEANUP]/artifacts_tmp_1/configs/grogu/libpayload.config"',
      ]),
      api.post_check(post_process.LogDoesNotContain, 'publish target configs',
                     'input', ['firmware_from_source', 'ebuild_logs']),
      builder='firmware-ap-postsubmit',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_AP,
          'bump_version': False,
          'set_suite_scheduling': True,
          'avb_enabled': False,
      },
  )

  yield test(
      'fw-branch-postsubmit',
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      builder='firmware-R126-15885.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'attestation_eligible': True,
          'buildspec_gs_path': 'gs://chromeos-manifest-versions/buildspecs/',
          'bump_version': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-R126-15885.B',
          },
          'set_suite_scheduling': True,
      },
  )

  yield test(
      'ec-branch-postsubmit',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.Parse(
              """{
  "builderConfigs": [
    {
      "artifacts": {
        "artifactsGsBucket": "chromeos-image-archive",
        "artifactsInfo": {
          "firmware": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "FIRMWARE_TARBALL",
                  "FIRMWARE_TARBALL_INFO",
                  "FIRMWARE_TOKEN_DATABASE"
                ]
              }
            ]
          }
        },
        "prebuilts": "PRIVATE",
        "prebuiltsGsBucket": "chromeos-prebuilt"
      },
      "general": {
        "firmwareLocation": "PLATFORM_ZEPHYR"
      },
      "id": {
        "bucket": "firmware",
        "name": "firmware-brox-16080.B-branch",
        "type": "POSTSUBMIT"
      }
    }
  ]
}""", BuilderConfigs()), step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          BROX_ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(BROX_ZEPHYR_METADATA)),
      # TODO(b/358654822): When DLM can handle multiple artifacts per version, revisit this.
      api.post_check(
          post_process.LogDoesNotContain,
          'sending pub/sub notifications.publish artifacts to pubsub.build status pubsub update',
          'message', ['artifacts']),
      api.post_check(
          post_process.LogDoesNotContain,
          'sending pub/sub notifications.publish artifacts to pubsub (2).build status pubsub update',
          'message', ['artifacts']),
      api.post_check(
          post_process.LogContains,
          'sending pub/sub notifications.publish artifacts to pubsub (3).build status pubsub update',
          'message', [
              'artifacts',
              'gs://firmware-image-archive/brox/firmware-brox-16080.B/1234.56.0/brox/firmware_from_source.tar.bz2'
          ]),
      api.post_check(
          post_process.DoesNotRun,
          'sending pub/sub notifications.publish artifacts to pubsub (4)'),
      builder='firmware-brox-16080.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'attestation_eligible': True,
          'buildspec_gs_path': 'gs://chromeos-manifest-versions/buildspecs/',
          'bump_version': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-brox-16080.B',
          },
          'set_suite_scheduling': True,
      },
  )

  # A test that is as real as possible. Copied from go/bbid/8682355855772186353
  # Config lives in recipe_modules/cros_infra_config/test_builder_configs.json
  # not here.
  yield test(
      'firmware-ec-R148-16640.2.B-branch',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.Parse(
              """{
  "builderConfigs": [
    {
      "id": {
        "name": "firmware-ec-R148-16640.2.B-branch",
        "type": "POSTSUBMIT",
        "bucket": "firmware"
      },
      "general": {
        "critical": true,
        "environment": "PRODUCTION",
        "runWhen": {
          "mode": "ALWAYS_RUN"
        },
        "sdkCacheVersion": 1,
        "manifest": "PRIVATE",
        "firmwareLocation": "PLATFORM_ZEPHYR",
        "publishImageSizes": true
      },
      "artifacts": {
        "prebuilts": "NONE",
        "artifactsGsBucket": "chromeos-image-archive",
        "artifactsInfo": {
          "toolchain": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "CLANG_CRASH_DIAGNOSES"
                ]
              }
            ]
          },
          "image": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "DLC_IMAGE"
                ]
              },
              {
                "artifactTypes": [
                  "LICENSE_CREDITS"
                ]
              }
            ]
          },
          "sysroot": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "DEBUG_SYMBOLS"
                ]
              },
              {
                "artifactTypes": [
                  "BREAKPAD_DEBUG_SYMBOLS"
                ]
              }
            ]
          },
          "firmware": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "FIRMWARE_TARBALL",
                  "FIRMWARE_TARBALL_INFO",
                  "FIRMWARE_TOKEN_DATABASE"
                ],
                "location": "PLATFORM_ZEPHYR"
              }
            ]
          }
        },
        "attestationEligible": true
      },
      "chrome": {
        "internal": true
      },
      "build": {
        "useFlags": [
          {
            "flag": "chrome_internal"
          }
        ],
        "sdkUpdate": {
          "sdkUpdateRunSpec": "NO_RUN"
        },
        "installPackages": {
          "disableGoma": true,
          "dependencies": "ALL_DEPENDENCIES"
        }
      },
      "unitTests": {
        "ebuildsRunSpec": "RUN",
        "dependencies": "ALL_DEPENDENCIES"
      },
      "updateChroot": {
        "runSpec": "NO_RUN"
      }
    }
  ]
}""", BuilderConfigs()), step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          (Path(__file__).parent.resolve() /
           'firmware_test_r148_zephyr_artifacts.json').read_text()),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data(
          'reading metadata.read fw metadata',
          api.file.read_proto(
              json_format.Parse(
                  (Path(__file__).parent.resolve() /
                   'firmware_test_r148_zephyr_metadata.jsonpb').read_text(),
                  FirmwareArtifactInfo(), ignore_unknown_fields=True))),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      version='R148-16640.2.39',
      builder='firmware-ec-R148-16640.2.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'attestation_eligible': True,
          'avb_enabled': False,
          'buildspec_gs_path': 'gs://chromeos-manifest-versions/buildspecs/',
          'bump_version': False,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-R148-16640.2.B',
          },
          'set_suite_scheduling': True,
      },
  )

  sdk_pin_path = 'src/platform/foobar/sdk-version'
  yield test(
      'cq-sdk-pin',
      api.step_data(
          'read chromiumos-sdk pin.read [CLEANUP]/chromiumos_workspace/{}'
          .format(sdk_pin_path), api.file.read_text('2022.01.20.073008\n')),
      api.post_check(post_process.DoesNotRun,
                     'configure builder.cros_infra_config.gitiles-fetch-ref'),
      cq=True,
      dry_run=True,
      builder='fw-ec-cq',
      input_properties={
          'firmware_location': 3,
          'chromiumos_sdk_pin_file': sdk_pin_path,
      },
  )

  yield test(
      'upload-fail',
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          retcode=1),
      status='INFRA_FAILURE',
  )

  yield test(
      'working-upload-fail',
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          retcode=1),
      api.post_check(post_process.DoesNotRun, 'schedule legacy signing build'),
      input_properties=({
          'firmware_location': 1
      }),
      status='INFRA_FAILURE',
  )

  yield test(
      'fw-test-fail',
      api.step_data('test firmware.call build API script', retcode=1),
      api.post_check(post_process.MustRun, 'Upload EC Firmware test results'),
      input_properties=({
          'firmware_location': common_pb2.PLATFORM_ZEPHYR
      }),
      status='FAILURE',
  )

  yield test(
      'upload-test-results-fail',
      api.step_data('Upload EC Firmware test results.run', retcode=1),
      api.post_check(
          post_process.StepTextContains,
          'Upload EC Firmware test results',
          ['Failed to upload test results'],
      ),
      api.post_check(post_process.StepFailure,
                     'Upload EC Firmware test results.run'), input_properties=({
                         'firmware_location': common_pb2.PLATFORM_ZEPHYR
                     }))

  yield test(
      'upload-renode-test-results-fail',
      api.step_data('Upload Renode Firmware test results.renode results',
                    api.file.glob_paths(['src/platform/ec/test_results.json'])),
      api.step_data('Upload Renode Firmware test results.run', retcode=1),
      api.post_check(
          post_process.StepTextContains,
          'Upload Renode Firmware test results',
          ['Failed to upload test results'],
      ),
      api.post_check(post_process.StepFailure,
                     'Upload Renode Firmware test results.run'),
      input_properties=({
          'firmware_location': common_pb2.PLATFORM_RENODE
      }))

  yield test(
      'signing-invocation',
      api.post_check(post_process.MustRun, 'schedule legacy signing build'),
      builder='fw-ec-postsubmit', input_properties={
          'firmware_location': 1,
          'signing_allowed_builder_names': ['fw-ec-postsubmit'],
          'sign_image_properties': get_signing_image_props_for_test(),
      })

  yield test(
      'staging-signing-invocation',
      api.post_check(post_process.MustRun, 'schedule legacy signing build'),
      builder='fw-ec-postsubmit', bucket='staging', input_properties={
          'firmware_location':
              1,
          'signing_allowed_builder_names': ['fw-ec-postsubmit'],
          'sign_image_properties':
              get_signing_image_props_for_test(is_staging=True),
      })

  yield test('output-binary-sizes',
             api.post_check(post_process.MustRun, 'output binary sizes'),
             api.post_check(post_process.MustRun, 'output got_revision'))

  yield test(
      'create test containers',
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(
          post_process.MustRun,
          'Create test containers.create test service containers.upload container metadata.gsutil upload'
      ), builder='amd64-generic-snapshot', input_properties={
          '$chromeos/build_menu': {
              'build_target': {
                  'name': 'amd64-generic',
              },
              'container_version_format':
                  '{staging?}{build-target}-snapshot.{cros-version}-{bbid}',
          },
          '$chromeos/cros_relevance': {
              'force_postsubmit_relevance': True
          }
      })

  yield test(
      'create test containers exception',
      api.step_data(
          'Create test containers.call chromite.api.PackageService/GetTargetVersions.call build API script',
          retcode=1),
      api.post_check(
          post_process.DoesNotRun,
          'Create test containers.create test service containers.upload container metadata.gsutil upload'
      ),
      api.post_check(post_process.StepTextContains, 'Create test containers',
                     ['Failed to create containers']),
      builder='amd64-generic-snapshot', input_properties={
          '$chromeos/build_menu': {
              'build_target': {
                  'name': 'amd64-generic',
              },
              'container_version_format':
                  '{staging?}{build-target}-snapshot.{cros-version}-{bbid}',
          },
          '$chromeos/cros_relevance': {
              'force_postsubmit_relevance': True
          }
      })

  yield test(
      'gsutil-publish-timeout-retry-success',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.Parse(
              """{
  "builderConfigs": [
    {
      "artifacts": {
        "artifactsGsBucket": "chromeos-image-archive",
        "artifactsInfo": {
          "firmware": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "FIRMWARE_TARBALL",
                  "FIRMWARE_TARBALL_INFO",
                  "FIRMWARE_TOKEN_DATABASE"
                ]
              }
            ]
          }
        },
        "prebuilts": "PRIVATE",
        "prebuiltsGsBucket": "chromeos-prebuilt"
      },
      "general": {
        "firmwareLocation": "PLATFORM_ZEPHYR"
      },
      "id": {
        "bucket": "firmware",
        "name": "firmware-R126-15886.2.B-branch",
        "type": "POSTSUBMIT"
      }
    }
  ]
}""", BuilderConfigs()), step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.step_data('publish artifacts by board.gsutil cp',
                    times_out_after=901),
      builder='firmware-R126-15886.2.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'attestation_eligible': True,
          'buildspec_gs_path': 'gs://chromeos-manifest-versions/buildspecs/',
          'bump_version': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-R126-15886.2.B',
          },
          'set_suite_scheduling': True,
      },
  )

  yield test(
      'gsutil-publish-timeout-retry-fail',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.Parse(
              """{
  "builderConfigs": [
    {
      "artifacts": {
        "artifactsGsBucket": "chromeos-image-archive",
        "artifactsInfo": {
          "firmware": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "FIRMWARE_TARBALL",
                  "FIRMWARE_TARBALL_INFO",
                  "FIRMWARE_TOKEN_DATABASE"
                ]
              }
            ]
          }
        },
        "prebuilts": "PRIVATE",
        "prebuiltsGsBucket": "chromeos-prebuilt"
      },
      "general": {
        "firmwareLocation": "PLATFORM_ZEPHYR"
      },
      "id": {
        "bucket": "firmware",
        "name": "firmware-R126-15886.2.B-branch",
        "type": "POSTSUBMIT"
      }
    }
  ]
}""", BuilderConfigs()), step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.step_data('publish artifacts by board.gsutil cp',
                    times_out_after=901),
      api.step_data('publish artifacts by board.gsutil cp (2)',
                    times_out_after=901),
      api.step_data('publish artifacts by board.gsutil cp (3)',
                    times_out_after=901),
      builder='firmware-R126-15886.2.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          'attestation_eligible': True,
          'buildspec_gs_path': 'gs://chromeos-manifest-versions/buildspecs/',
          'bump_version': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-R126-15886.2.B',
          },
          'set_suite_scheduling': True,
      },
      status='INFRA_FAILURE',
  )

  yield test(
      'build-and-upload-fail',
      api.step_data('build firmware.call build API script', retcode=1),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          retcode=1),
      api.post_check(post_process.MustRun, 'build firmware'),
      api.post_check(post_process.MustRun, 'upload artifacts'),
      api.post_check(post_process.MustRun, 'Upload artifacts failed (ignored)'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      api.post_check(post_process.DoesNotRun, 'schedule legacy signing build'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      status='FAILURE',
  )

  b1 = api.buildbucket.ci_build_message(build_id=123, status="SUCCESS")
  b3 = api.buildbucket.ci_build_message(build_id=125, status="SUCCESS")
  b4 = api.buildbucket.ci_build_message(build_id=126, status="SUCCESS")
  artifacts1 = struct_pb2.Struct()
  artifacts1.update({"gs_bucket": "my-bucket", "gs_path": "my-path"})
  b1.output.properties.update({"artifacts": artifacts1})

  b2 = api.buildbucket.ci_build_message(build_id=124, status="SUCCESS")
  artifacts2 = struct_pb2.Struct()
  artifacts2.update({"gs_bucket": "my-bucket", "gs_path": "my-path"})
  b2.output.properties.update({"artifacts": artifacts2})

  b_fail = api.buildbucket.ci_build_message(build_id=125, status="FAILURE")
  b_miss = api.buildbucket.ci_build_message(build_id=130, status="SUCCESS")
  b_miss.output.properties.update({"artifacts": {}})

  yield test(
      "dynamic-shard-missing-artifacts",
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b_miss],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      cq=True,
      dry_run=True,
      builder="fw-ec-cq",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
      },
  )

  yield test(
      "dynamic-shard-worker",
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      cq=True,
      dry_run=True,
      builder="fw-ec-cq",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 1,
      },
  )

  # Order ALL_FILTERED before ALL_MERGED (matching real Zephyr stdout) so
  # tests prove ALL_MERGED takes priority over insertion order.
  mock_coverage_data = {
      "metrics": {
          "value": [
              {
                  "name": "ALL_FILTERED",
                  "coveragePercent": 86.2,
                  "coveredLines": 10000,
                  "totalLines": 11600,
              },
              {
                  "name": "ALL_MERGED",
                  "coveragePercent": 84.5,
                  "coveredLines": 12345,
                  "totalLines": 15000,
              },
          ]
      }
  }
  expected_coverage_summary = {
      "ALL_MERGED": {
          "coverage_percent": 84.5,
          "covered_lines": 12345,
          "total_lines": 15000,
      },
      "ALL_FILTERED": {
          "coverage_percent": 86.2,
          "covered_lines": 10000,
          "total_lines": 11600,
      },
  }
  expected_coverage_summary_re = (
      r"^All 2 shards succeeded\.\n\nLine coverage: 84\.5% \(12345/15000\)$")
  mock_coverage_metrics = json.dumps(mock_coverage_data)
  mock_zephyr_coverage_stdout = (
      "INFO:zmake.repository_prep:Copying files {override}\n"
      "cd /tmp/shard_0; tar xvjf shard_0_coverage.tbz2\n"
      "lcov.info\n"
      "Summary coverage rate:\n"
      "  lines.......: 84.5% (12345 of 15000 lines)\n" +
      json.dumps(mock_coverage_data, indent=2, sort_keys=True) + "\n")

  yield test(
      "dynamic-shard-fanout",
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2, b3, b4],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      api.step_data(
          "schedule and wait for shards.merge coverage shards",
          stdout=api.raw_io.output_text(mock_coverage_metrics),
      ),
      api.post_check(
          post_process.PropertyEquals,
          "coverage_summary",
          expected_coverage_summary,
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          expected_coverage_summary_re,
      ),
      api.post_check(
          post_process.MustRun,
          "schedule and wait for shards.publish event.publish message",
      ),
      cq=True,
      dry_run=True,
      builder="fw-ec-cq",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
      },
  )

  def make_cq_builder_config(name):
    return json_format.Parse(
        f"""{{
  "builderConfigs": [
    {{
      "id": {{
        "name": "{name}",
        "type": "CQ",
        "bucket": "cq"
      }},
      "general": {{
        "firmwareLocation": "PLATFORM_ZEPHYR"
      }},
      "build": {{
        "applyGerritChanges": true
      }}
    }}
  ]
}}""", BuilderConfigs())

  yield test(
      "dynamic-shard-orchestrator",
      api.cros_infra_config.override_builder_configs_test_data(
          make_cq_builder_config("firmware-zephyr-cov-orchestrator"),
          step_name=("schedule and wait for shards."
                     "configure builder.cros_infra_config"),
      ),
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2, b3, b4],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      api.step_data(
          "schedule and wait for shards.merge coverage shards",
          stdout=api.raw_io.output_text(mock_coverage_metrics),
      ),
      api.post_check(
          post_process.LogContains,
          "schedule and wait for shards.buildbucket.schedule",
          "request",
          [
              '"builder": "firmware-zephyr-cov-cq"',
              '"key": "hide-in-gerrit"',
              '"value": "true"',
              '"key": "hide-test-results-in-gerrit"',
              '"key": "parent_buildbucket_id"',
          ],
      ),
      api.post_check(
          post_process.PropertyEquals,
          "coverage_summary",
          expected_coverage_summary,
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          expected_coverage_summary_re,
      ),
      api.post_check(
          post_process.MustRun,
          "schedule and wait for shards.publish event.publish message",
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder="firmware-zephyr-cov-orchestrator",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
      },
  )

  def _coverage_stdout_test(name, stdout_text, *extra_checks):
    return test(
        name,
        api.buildbucket.simulated_collect_output(
            [b1, b2, b3, b4],
            step_name="schedule and wait for shards.collect shard builds",
        ),
        api.step_data(
            "schedule and wait for shards.merge coverage shards",
            stdout=api.raw_io.output_text(stdout_text),
        ),
        *extra_checks,
        api.post_process(post_process.DropExpectation),
        cq=True,
        dry_run=True,
        builder="fw-ec-cq",
        input_properties={
            "firmware_location": common_pb2.PLATFORM_ZEPHYR,
            "code_coverage": True,
            "chromiumos_sdk_pin_file": sdk_pin_path,
            "shard_count": 2,
            "shard_index": 0,
        },
    )

  # Regression tests for b/501071705: Zephyr merge_shards prints tar/lcov log
  # lines to stdout before the trailing indented JSON block, and unexpected
  # stdout or malformed JSON schemas must fail closed without crashing.
  yield _coverage_stdout_test(
      "dynamic-shard-fanout-leading-logs",
      mock_zephyr_coverage_stdout,
      api.post_check(
          post_process.PropertyEquals,
          "coverage_summary",
          expected_coverage_summary,
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          expected_coverage_summary_re,
      ),
  )

  yield _coverage_stdout_test(
      "dynamic-shard-fanout-non-json-coverage-stdout",
      "tar xvjf coverage.tbz2\nlcov done\n",
      api.post_check(
          post_process.DoesNotRun,
          "schedule and wait for shards.output coverage summary",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r"^All 2 shards succeeded\.$",
      ),
  )

  yield _coverage_stdout_test(
      "dynamic-shard-fanout-invalid-coverage-json",
      "INFO: merge log\n{not valid json}\n",
      api.post_check(
          post_process.DoesNotRun,
          "schedule and wait for shards.output coverage summary",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r"^All 2 shards succeeded\.$",
      ),
  )

  yield _coverage_stdout_test(
      "dynamic-shard-fanout-malformed-coverage-schema",
      json.dumps({
          "metrics": {
              "value": ["not-a-dict", {
                  "name": ["unhashable"]
              }, {
                  "name": ""
              }]
          }
      }) + "\n",
      api.post_check(
          post_process.DoesNotRun,
          "schedule and wait for shards.output coverage summary",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r"^All 2 shards succeeded\.$",
      ),
  )

  yield test(
      "dynamic-shard-custom-builder-name",
      api.cros_infra_config.override_builder_configs_test_data(
          make_cq_builder_config("custom-orchestrator"),
          step_name=("schedule and wait for shards."
                     "configure builder.cros_infra_config"),
      ),
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2, b3, b4],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      api.post_check(
          post_process.LogContains,
          "schedule and wait for shards.buildbucket.schedule",
          "request",
          [
              '"builder": "custom-worker-cq"',
              '"key": "hide-in-gerrit"',
              '"value": "true"',
          ],
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r"^All 2 shards succeeded\.$",
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder="custom-orchestrator",
      input_properties={
          "firmware_location": 2,
          "code_coverage": False,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
          "shard_builder_name": "custom-worker-cq",
      },
  )

  yield test(
      "sharding-with-bump-version-fails",
      api.post_check(post_process.StatusFailure),
      api.post_check(post_process.SummaryMarkdownRE,
                     ".*bump_version is not supported.*"),
      api.post_check(post_process.DropExpectation),
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "bump_version": True,
          "shard_count": 2,
          "shard_index": 1,
      },
      status="FAILURE",
  )

  yield test(
      "dynamic-shard-fanout-failure",
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b_fail],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      cq=True,
      dry_run=True,
      builder="fw-ec-cq",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
      },
      status="FAILURE",
  )

  yield test(
      "dynamic-shard-fanout-deadline",
      api.time.seed(1000),
      api.time.step(0),
      api.context.luci_context(
          deadline=sections_pb2.Deadline(soft_deadline=1000 + 3600 * 5),
      ),
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      api.step_data(
          "schedule and wait for shards.include sub resultdb invocations",
          retcode=123,
      ),
      api.post_check(
          post_process.StepWarning,
          "schedule and wait for shards.include sub resultdb invocations",
      ),
      api.post_check(
          lambda check,
          steps: check(steps[
              "schedule and wait for shards.collect shard builds.wait"].timeout
                       == 3600 * 5 - 5 * 60),
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder="fw-ec-cq",
      input_properties={
          "firmware_location": 2,
          "code_coverage": False,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "shard_count": 2,
          "shard_index": 0,
      },
  )

  yield test(
      "dynamic-shard-fanout-gitiles-commit-prop",
      api.post_check(
          post_process.MustRun,
          "schedule and wait for shards.configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2],
          step_name="schedule and wait for shards.collect shard builds",
      ),
      api.post_check(
          lambda check,
          steps: check('"gitiles_commit"' not in steps[
              "schedule and wait for shards.buildbucket.schedule"].stdin),
      ),
      api.post_process(post_process.DropExpectation),
      builder="fw-ec-postsubmit",
      revision=None,
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "gitiles_commit": {
              "host": "chrome-internal.googlesource.com",
              "project": "chromeos/manifest-internal",
              "ref": "refs/heads/main",
          },
          "shard_count": 2,
          "shard_index": 0,
      },
  )

  yield test(
      "dynamic-shard-worker-gitiles-commit-prop",
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.gitiles-fetch-ref",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "configure builder.cros_infra_config.gitiles-fetch-ref",
      ),
      api.post_process(post_process.DropExpectation),
      builder="fw-ec-postsubmit",
      git_repo="https://chrome-internal.googlesource.com/chromeos/manifest-internal",
      input_properties={
          "firmware_location": 2,
          "code_coverage": True,
          "chromiumos_sdk_pin_file": sdk_pin_path,
          "gitiles_commit": {
              "host": "chrome-internal.googlesource.com",
              "project": "chromeos/manifest-internal",
              "ref": "refs/heads/main",
          },
          "shard_count": 2,
          "shard_index": 1,
      },
  )

  branch_commit = {
      'host': 'chrome-internal.googlesource.com',
      'project': 'chromeos/manifest-internal',
      'ref': 'refs/heads/firmware-R157-16852.2.B',
  }

  def _shard_child(
      build_id: int,
      tarballs: Sequence[str],
      configs: Sequence[str],
      sizes: Optional[Mapping[str, Any]] = None,
  ) -> build_pb2.Build:
    msg = api.buildbucket.ci_build_message(build_id=build_id, status='SUCCESS')
    fba = {
        'FIRMWARE_TARBALL': list(tarballs),
        'FIRMWARE_TARBALL_INFO': ['firmware_metadata.jsonpb', *configs],
        'FIRMWARE_TOKEN_DATABASE': ['tokens.bin'],
    }
    art = {
        'gs_bucket': 'chromeos-image-archive',
        'gs_path': f'firmware-zephyr-postsubmit/R99-1234.56.0-{build_id}',
        'files_by_artifact': fba,
    }
    msg.output.properties.update({'artifacts': art, **(sizes or {})})
    return msg

  def _shard_test(
      name: str,
      *args: Any,
      shard_index: int = 0,
      shard_count: int = 2,
      loc: int = common_pb2.PLATFORM_ZEPHYR,
      extra: Optional[Mapping[str, Any]] = None,
      **kwargs: Any,
  ) -> recipe_test_api.TestData:
    props = {
        'firmware_location': loc,
        'shard_count': shard_count,
        'shard_index': shard_index,
        **(extra or {}),
    }
    kwargs.setdefault('builder', 'firmware-zephyr-postsubmit')
    return test(
        name,
        *args,
        api.post_process(post_process.DropExpectation),
        input_properties=props,
        **kwargs,
    )

  collect_step = 'schedule and wait for shards.collect shard builds'
  branch_props = {
      'set_suite_scheduling': True,
      'gitiles_commit': branch_commit,
  }
  int_repo = (
      'https://chrome-internal.googlesource.com/chromeos/manifest-internal')
  s201 = _shard_child(
      201,
      ['brox.EC.tar.bz2', 'brox/firmware_from_source.tar.bz2'],
      ['configs/brox/ec-ro.config', 'configs/brox/ec-rw.config'],
      {'binary_sizes': {
          'brox_RO': 1024,
          'brox_pct': 12.5,
      }},
  )
  s202 = _shard_child(
      202,
      ['karis.EC.tar.bz2', 'rex/firmware_from_source.tar.bz2'],
      ['configs/karis/ec-ro.config'],
      {'binary_sizes': {
          'karis_RO': 2048
      }},
  )
  s203 = _shard_child(
      203,
      ['screebo.EC.tar.bz2', 'rex/firmware_from_source.tar.bz2'],
      ['configs/screebo/ec.config'],
  )
  s204 = _shard_child(204, ['brox.EC_elf.tar.bz2'], [])

  yield _shard_test(
      'ec-branch-postsubmit-shard-worker',
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service',
          'ArtifactsService/Get',
          '{}',
      ),
      api.cros_build_api.set_api_return(
          'upload artifacts',
          'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_CONFIG_ARTIFACTS,
      ),
      api.post_check(post_process.MustRun, 'build firmware'),
      api.post_check(post_process.MustRun, 'upload artifacts'),
      api.post_check(post_process.DoesNotRun,
                     'upload artifacts.publish artifacts'),
      api.post_check(post_process.MustRun, 'Upload EC Firmware test results'),
      api.post_check(post_process.DoesNotRun, 'snoop: report_stage'),
      api.post_check(post_process.DoesNotRun, 'reading metadata'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(post_process.DoesNotRun, 'publish target configs'),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_check(post_process.PropertyEquals, 'suite_scheduling', 'False'),
      shard_count=4,
      shard_index=1,
      extra=branch_props,
      git_repo=int_repo,
  )

  expected_merged_fba = {
      'FIRMWARE_TARBALL': [
          'brox.EC.tar.bz2',
          'brox/firmware_from_source.tar.bz2',
          'karis.EC.tar.bz2',
          'rex/firmware_from_source.tar.bz2',
          'screebo.EC.tar.bz2',
          'brox.EC_elf.tar.bz2',
      ],
      'FIRMWARE_TARBALL_INFO': [
          'firmware_metadata.jsonpb',
          'configs/brox/ec-ro.config',
          'configs/brox/ec-rw.config',
          'configs/karis/ec-ro.config',
          'configs/screebo/ec.config',
      ],
      'FIRMWARE_TOKEN_DATABASE': ['tokens.bin'],
  }

  yield _shard_test(
      'ec-branch-postsubmit-shard-coordinator',
      api.time.seed(1000),
      api.time.step(0),
      api.context.luci_context(
          deadline=sections_pb2.Deadline(soft_deadline=1000 + 3600 * 5),
      ),
      api.buildbucket.simulated_collect_output([s201, s202, s203, s204],
                                               step_name=collect_step),
      api.step_data(
          'download shard artifacts.gsutil download shard 201',
          times_out_after=16 * 60,
      ),
      api.step_data(
          'reading metadata.read fw metadata',
          api.file.read_proto(ZEPHYR_SHARED_METADATA),
      ),
      api.post_check(
          lambda check,
          steps: check(steps[
              'schedule and wait for shards.collect shard builds.wait'].timeout
                       == 3600 * 5 - 30 * 60),
      ),
      api.post_check(
          lambda check,
          steps: check('shard_index_0' not in steps['output got_revision'].env.
                       get('USE', '')),
      ),
      api.post_check(
          post_process.MustRun,
          'download shard artifacts.gsutil download shard 201 (2)',
      ),
      api.post_check(
          post_process.MustRun,
          'download shard artifacts.gsutil download shard 204',
      ),
      api.post_check(
          post_process.MustRun,
          'upload artifacts.merge firmware shard bundles',
      ),
      api.post_check(
          post_process.MustRun,
          'upload artifacts.set artifact_link property',
      ),
      api.post_check(
          post_process.PropertyMatchesCallable,
          'artifacts',
          lambda check,
          val: check(val['files_by_artifact'] == expected_merged_fba),
      ),
      api.post_check(post_process.MustRun, 'snoop: report_stage'),
      api.post_check(post_process.MustRun, 'publish artifacts by board'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(
          post_process.LogContains,
          'publish target configs',
          'input',
          ['"target": "brox"', '"target": "karis"', '"target": "screebo"'],
      ),
      api.post_check(post_process.MustRun,
                     'publish firmware pointers.update pointers'),
      api.post_check(post_process.DoesNotRun, 'build firmware'),
      api.post_check(post_process.DoesNotRun, 'test firmware'),
      api.post_check(post_process.DoesNotRun,
                     'Upload EC Firmware test results'),
      api.post_check(post_process.PropertyEquals, 'suite_scheduling', 'True'),
      api.post_check(
          post_process.PropertyEquals,
          'binary_sizes',
          {
              'brox_RO': 1024,
              'brox_pct': 12.5,
              'karis_RO': 2048,
          },
      ),
      shard_count=4,
      shard_index=0,
      extra=branch_props,
      git_repo=int_repo,
  )

  brox_branch_configs = json_format.ParseDict(
      {
          'builderConfigs': [{
              'artifacts': {
                  'artifactsGsBucket': 'chromeos-image-archive',
                  'artifactsInfo': {
                      'firmware': {
                          'outputArtifacts': [{
                              'artifactTypes': [
                                  'FIRMWARE_TARBALL',
                                  'FIRMWARE_TARBALL_INFO',
                                  'FIRMWARE_TOKEN_DATABASE',
                              ],
                          }],
                      },
                  },
              },
              'general': {
                  'firmwareLocation': 'PLATFORM_ZEPHYR'
              },
              'id': {
                  'bucket': 'firmware',
                  'name': 'firmware-brox-16080.B-branch',
                  'type': 'POSTSUBMIT',
              },
          }],
      },
      BuilderConfigs(),
  )

  yield _shard_test(
      'firmware-brox-branch-shard-coordinator',
      api.cros_infra_config.override_builder_configs_test_data(
          brox_branch_configs, step_name='configure builder.cros_infra_config'),
      api.buildbucket.simulated_collect_output([s201, s204],
                                               step_name=collect_step),
      api.step_data(
          'reading metadata.read fw metadata',
          api.file.read_proto(BROX_ZEPHYR_METADATA),
      ),
      api.post_check(post_process.MustRun, 'publish artifacts by board'),
      api.post_check(
          post_process.MustRun,
          'sending pub/sub notifications.publish artifacts to pubsub',
      ),
      builder='firmware-brox-16080.B-branch',
      shard_count=2,
      shard_index=0,
      extra={
          'set_suite_scheduling': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-brox-16080.B',
          },
      },
      git_repo=int_repo,
  )

  yield _shard_test(
      'renode-postsubmit-shard-coordinator',
      api.buildbucket.simulated_collect_output([b1, b2],
                                               step_name=collect_step),
      api.post_check(post_process.DoesNotRun, 'setup workspace'),
      api.post_check(post_process.DoesNotRun, 'download shard artifacts'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      loc=common_pb2.PLATFORM_RENODE,
  )

  yield _shard_test(
      'ec-branch-postsubmit-shard-coordinator-shard-failure',
      api.buildbucket.simulated_collect_output([s201, b_fail],
                                               step_name=collect_step),
      api.post_check(post_process.DoesNotRun, 'setup workspace'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      status='FAILURE',
  )

  b_dot = api.buildbucket.ci_build_message(build_id=131, status='SUCCESS')
  b_dot.output.properties.update({
      'artifacts': {
          'gs_bucket': 'chromeos-image-archive',
          'gs_path': 'firmware-zephyr-postsubmit/R99-1234.56.0-131',
          'files_by_artifact': {
              'FIRMWARE_TARBALL': ['.'],
              'BAD_TYPE': 'ignored',
          },
      }
  })

  yield _shard_test(
      'ec-branch-postsubmit-shard-coordinator-missing-artifacts',
      api.buildbucket.simulated_collect_output([s201, b_miss, b_dot],
                                               step_name=collect_step),
      api.post_check(
          post_process.SummaryMarkdownRE,
          '.*shards missing artifacts: 130,131.*',
      ),
      api.post_check(post_process.DoesNotRun, 'setup workspace'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      status='FAILURE',
  )

  yield _shard_test(
      'ec-branch-postsubmit-shard-coordinator-download-failure',
      api.buildbucket.simulated_collect_output([s201, s204],
                                               step_name=collect_step),
      api.step_data(
          'download shard artifacts.gsutil download shard 201',
          retcode=1,
      ),
      api.post_check(
          post_process.DoesNotRun,
          'download shard artifacts.gsutil download shard 201 (2)',
      ),
      api.post_check(post_process.DoesNotRun, 'upload artifacts'),
      status='INFRA_FAILURE',
  )

  yield test(
      'dynamic-shard-fanout-ap',
      api.post_check(
          post_process.DoesNotRun,
          'configure builder.cros_infra_config.gitiles-fetch-ref',
      ),
      api.buildbucket.simulated_collect_output(
          [b1, b2],
          step_name='schedule and wait for shards.collect shard builds',
      ),
      api.post_check(
          post_process.StepCommandContains,
          'schedule and wait for shards.download shard coverage.'
          'create shards dir',
          [
              '[CLEANUP]/chromiumos_workspace/'
              'src/platform/rules_cros_firmware/ap/shards',
          ],
      ),
      api.post_check(
          post_process.StepCommandContains,
          'schedule and wait for shards.merge coverage shards',
          [
              '/mnt/host/source/src/platform/rules_cros_firmware/ap/'
              'firmware_builder.py',
              'merge-shards',
              '--merge-dir',
              '/mnt/host/source/src/platform/rules_cros_firmware/ap/shards',
          ],
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder='fw-ec-cq',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_AP,
          'code_coverage': True,
          'chromiumos_sdk_pin_file': sdk_pin_path,
          'shard_count': 2,
          'shard_index': 0,
      },
  )

  ap_branch_builder_configs = BuilderConfigs()
  ap_branch_builder_configs.CopyFrom(AP_BUILDER_CONFIGS)
  ap_branch_builder_configs.builder_configs[
      0].id.name = 'firmware-ap-R160-16905.2.B-branch'

  yield test(
      'publish-android-ap-builder-pointers',
      api.cros_infra_config.override_builder_configs_test_data(
          ap_branch_builder_configs,
          step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          AP_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(AP_METADATA)),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "atria/firmware-ap-R160-16905.2.B/LATEST"',
              '"object_path": "atria/ANDROID-BUILDER-penghu"',
              '"object_path": "skywalker/ANDROID-BUILDER-grogu"',
              '"value": "firmware-ap-R160-16905.2.B"',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['AP-BUILDER', 'EC-BUILDER', 'firmware_from_source'],
      ),
      api.post_process(post_process.DropExpectation),
      builder='firmware-ap-R160-16905.2.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_AP,
          'avb_enabled': True,
          '$chromeos/firmware_pointers': {
              'publish_builder_pointers': True,
          },
      },
  )

  ec_branch_builder_configs = json_format.ParseDict(
      {
          'builderConfigs': [{
              'artifacts': {
                  'artifactsGsBucket': 'chromeos-image-archive',
                  'artifactsInfo': {
                      'firmware': {
                          'outputArtifacts': [{
                              'artifactTypes': [
                                  'FIRMWARE_TARBALL',
                                  'FIRMWARE_TARBALL_INFO',
                                  'FIRMWARE_TOKEN_DATABASE',
                              ],
                          }],
                      },
                  },
              },
              'build': {
                  'applyGerritChanges': True,
              },
              'general': {
                  'firmwareLocation': 'PLATFORM_ZEPHYR',
              },
              'id': {
                  'bucket': 'postsubmit',
                  'name': 'firmware-ec-R160-16905.2.B-branch',
                  'type': 'POSTSUBMIT',
              },
          }],
      },
      BuilderConfigs(),
  )

  yield test(
      'publish-ec-builder-pointers',
      api.cros_infra_config.override_builder_configs_test_data(
          ec_branch_builder_configs,
          step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "brox/firmware-ec-R160-16905.2.B/LATEST"',
              '"object_path": "brox/EC-BUILDER-brox"',
              '"object_path": "rex/EC-BUILDER-karis"',
              '"object_path": "rex/EC-BUILDER-screebo"',
              '"value": "firmware-ec-R160-16905.2.B"',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['EC_elf', 'AP-BUILDER', 'ANDROID-BUILDER'],
      ),
      api.post_process(post_process.DropExpectation),
      builder='firmware-ec-R160-16905.2.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          '$chromeos/firmware_pointers': {
              'publish_builder_pointers': True,
          },
      },
  )

  yield test(
      'skip-pointers-with-gerrit-changes',
      api.cros_infra_config.override_builder_configs_test_data(
          ec_branch_builder_configs,
          step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_CONFIG_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.post_check(post_process.MustRun, 'publish target configs.write rows'),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
      builder='firmware-ec-R160-16905.2.B-branch',
      extra_changes=[
          bb_common_pb2.GerritChange(
              host='chromium-review.googlesource.com',
              project='chromiumos/platform/ec',
              change=12345,
              patchset=1,
          ),
      ],
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          '$chromeos/firmware_pointers': {
              'publish_builder_pointers': True,
          },
      },
  )

  yield test(
      'publish-pointers-when-firmware-config-fails',
      api.cros_infra_config.override_builder_configs_test_data(
          ec_branch_builder_configs,
          step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          ZEPHYR_CONFIG_ARTIFACTS),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ZEPHYR_METADATA)),
      api.step_data('publish target configs.write rows', retcode=1),
      api.post_check(post_process.MustRun,
                     'publish firmware pointers.update pointers'),
      api.post_process(post_process.DropExpectation),
      builder='firmware-ec-R160-16905.2.B-branch',
      status='FAILURE',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
          '$chromeos/firmware_pointers': {
              'publish_builder_pointers': True,
          },
      },
  )

  # Regression test for b/594867851: boardless FIRMWARE_TARBALL artifacts
  # publish under _shared/<builder>/<version>/ instead of bucket root, while
  # FIRMWARE_TARBALL_INFO and FIRMWARE_TOKEN_DATABASE stay in
  # chromeos-image-archive only.
  noboard_metadata = FirmwareArtifactInfo(objects=[
      FirmwareArtifactInfo.ObjectInfo(
          file_name='brox.EC.tar.bz2', tarball_info=FirmwareArtifactInfo
          .TarballInfo(type='EC', board=['brox'])),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='servo_v4.EC.tar.bz2',
          tarball_info=FirmwareArtifactInfo.TarballInfo(type='EC')),
      FirmwareArtifactInfo.ObjectInfo(
          file_name='tokens.bin',
          token_info=FirmwareArtifactInfo.TokenDatabaseInfo(type='EC')),
  ])
  noboard_artifacts = api.json.dumps({
      'artifacts': {
          'artifacts': [
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL_INFO,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location':
                          common_pb2.Path.OUTSIDE,
                      'path':
                          '[CLEANUP]/artifacts_tmp_1/firmware_metadata.jsonpb',
                  }],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TARBALL,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': f'[CLEANUP]/artifacts_tmp_1/{obj.file_name}',
                  }
                            for obj in noboard_metadata.objects
                            if obj.HasField('tarball_info')],
              },
              {
                  'artifactType':
                      BuilderConfig.Artifacts.FIRMWARE_TOKEN_DATABASE,
                  'location':
                      common_pb2.PLATFORM_ZEPHYR,
                  'paths': [{
                      'location': common_pb2.Path.OUTSIDE,
                      'path': '[CLEANUP]/artifacts_tmp_1/tokens.bin',
                  }],
              },
          ],
      },
  })

  def _check_noboard_publish(check, steps):
    pub = steps['publish artifacts by board']
    check('gs publish dir: brox' in pub.links)
    check('gs publish dir: _shared' in pub.links)
    check('gs publish dir: NO BOARD' not in pub.links)
    check(pub.links['gs publish dir: _shared'].endswith(
        '/firmware-image-archive/_shared/firmware-brox-16080.B/1234.56.0'))
    cp_cmds = [
        ' '.join(step.cmd)
        for name, step in steps.items()
        if name.startswith('publish artifacts by board.gsutil cp')
    ]
    check(len(cp_cmds) == 2)
    check(
        any('brox.EC.tar.bz2' in cmd and
            'gs://firmware-image-archive/brox/firmware-brox-16080.B/1234.56.0/'
            in cmd for cmd in cp_cmds))
    check(
        any('servo_v4.EC.tar.bz2' in cmd and
            'gs://firmware-image-archive/_shared/firmware-brox-16080.B/1234.56.0/'
            in cmd for cmd in cp_cmds))
    for cmd in cp_cmds:
      check('firmware_metadata.jsonpb' not in cmd)
      check('tokens.bin' not in cmd)
      check('gs://firmware-image-archive/firmware-brox-16080.B/' not in cmd)

  yield test(
      'noboard-shared-and-skip-metadata-tokens',
      api.cros_infra_config.override_builder_configs_test_data(
          json_format.Parse(
              """{
  "builderConfigs": [
    {
      "artifacts": {
        "artifactsGsBucket": "chromeos-image-archive",
        "artifactsInfo": {
          "firmware": {
            "outputArtifacts": [
              {
                "artifactTypes": [
                  "FIRMWARE_TARBALL",
                  "FIRMWARE_TARBALL_INFO",
                  "FIRMWARE_TOKEN_DATABASE"
                ],
                "location": "PLATFORM_ZEPHYR"
              }
            ]
          }
        }
      },
      "general": {
        "firmwareLocation": "PLATFORM_ZEPHYR"
      },
      "id": {
        "bucket": "firmware",
        "name": "firmware-brox-16080.B-branch",
        "type": "POSTSUBMIT"
      }
    }
  ]
}""", BuilderConfigs()), step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          noboard_artifacts),
      api.path.files_exist(api.path.cleanup_dir /
                           'artifacts_tmp_1/firmware_metadata.jsonpb'),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(noboard_metadata)),
      api.post_check(_check_noboard_publish),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['_shared', 'servo_v4'],
      ),
      api.post_process(post_process.DropExpectation),
      builder='firmware-brox-16080.B-branch',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_ZEPHYR,
      },
  )

  def _ap_shard_child(build_id: int, board: str, model: str) -> build_pb2.Build:
    """Builds a synthetic completed AP worker-shard Buildbucket message.

    Args:
      build_id: Synthetic Buildbucket ID for the worker shard.
      board: Baseboard directory name for board-level archives.
      model: Model name for per-model firmware tarball and config files.

    Returns:
      Completed `Build` proto with AP `artifacts` output properties populated.
    """
    message = api.buildbucket.ci_build_message(build_id=build_id,
                                               status='SUCCESS')
    message.output.properties.update({
        'artifacts': {
            'gs_bucket': 'firmware-image-archive',
            'gs_path': f'firmware-ap-postsubmit/R99-1234.56.0-{build_id}',
            'files_by_artifact': {
                'FIRMWARE_TARBALL': [
                    f'{model}.1234.56.0.tar.bz2',
                    f'{board}/firmware_from_source.tar.bz2',
                    f'{board}/ebuild_logs.tar.xz',
                ],
                'FIRMWARE_TARBALL_INFO': [
                    'firmware_metadata.jsonpb',
                    f'configs/{model}/coreboot.config',
                    f'configs/{model}/depthcharge.config',
                    f'configs/{model}/libpayload.config',
                ],
            },
        },
    })
    return message

  ap_shard_one = _ap_shard_child(401, 'atria', 'penghu')
  ap_shard_two = _ap_shard_child(402, 'skywalker', 'grogu')
  ap_shard_metadata = FirmwareArtifactInfo(objects=[
      FirmwareArtifactInfo.ObjectInfo(
          file_name=name,
          tarball_info=FirmwareArtifactInfo.TarballInfo(type='MAIN',
                                                        board=[board]),
      ) for name, board in (
          ('penghu.1234.56.0.tar.bz2', 'atria'),
          ('atria/firmware_from_source.tar.bz2', 'atria'),
          ('atria/ebuild_logs.tar.xz', 'atria'),
          ('grogu.1234.56.0.tar.bz2', 'skywalker'),
          ('skywalker/firmware_from_source.tar.bz2', 'skywalker'),
          ('skywalker/ebuild_logs.tar.xz', 'skywalker'),
      )
  ])
  ap_postsubmit_builder_configs = BuilderConfigs()
  ap_postsubmit_builder_configs.CopyFrom(AP_BUILDER_CONFIGS)
  ap_postsubmit_config = ap_postsubmit_builder_configs.builder_configs[0]
  ap_postsubmit_config.artifacts.artifacts_gs_bucket = 'firmware-image-archive'
  ap_al_branch_builder_configs = BuilderConfigs()
  ap_al_branch_builder_configs.CopyFrom(ap_postsubmit_builder_configs)
  ap_al_branch_config = ap_al_branch_builder_configs.builder_configs[0]
  ap_al_branch_config.id.name = 'firmware-ap-R160-16905.2.B-branch'
  ap_al_branch_config.artifacts.attestation_eligible = True
  ap_postsubmit_properties = {
      'set_suite_scheduling': True,
      'avb_enabled': False
  }
  expected_ap_files_by_artifact = {
      'FIRMWARE_TARBALL': [
          'penghu.1234.56.0.tar.bz2',
          'atria/firmware_from_source.tar.bz2',
          'atria/ebuild_logs.tar.xz',
          'grogu.1234.56.0.tar.bz2',
          'skywalker/firmware_from_source.tar.bz2',
          'skywalker/ebuild_logs.tar.xz',
      ],
      'FIRMWARE_TARBALL_INFO': [
          'firmware_metadata.jsonpb',
          'configs/penghu/coreboot.config',
          'configs/penghu/depthcharge.config',
          'configs/penghu/libpayload.config',
          'configs/grogu/coreboot.config',
          'configs/grogu/depthcharge.config',
          'configs/grogu/libpayload.config',
      ],
  }
  expected_ap_destinations = (
      'gs://firmware-image-archive/atria/firmware-ap-postsubmit/1234.56.0/',
      'gs://firmware-image-archive/atria/firmware-ap-postsubmit/'
      '1234.56.0/atria/',
      'gs://firmware-image-archive/skywalker/firmware-ap-postsubmit/1234.56.0/',
      'gs://firmware-image-archive/skywalker/firmware-ap-postsubmit/'
      '1234.56.0/skywalker/',
  )

  yield _shard_test(
      'ap-postsubmit-shard-worker',
      api.cros_infra_config.override_builder_configs_test_data(
          ap_postsubmit_builder_configs,
          step_name='checking attestation eligibility'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'),
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts',
          AP_ARTIFACTS),
      api.post_check(_check_build_use_flags, 'shard_index_1 shard_count_2'),
      api.post_check(post_process.MustRun, 'test firmware'),
      api.post_check(
          post_process.LogContains,
          'upload artifacts.call '
          'chromite.api.FirmwareService/BundleFirmwareArtifacts',
          'request',
          ['"flag": "shard_index_1"', '"flag": "shard_count_2"'],
      ),
      api.post_check(post_process.DoesNotRun, 'reading metadata'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(post_process.DoesNotRun, 'publish target configs'),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_check(post_process.PropertyEquals, 'suite_scheduling', 'False'),
      builder='firmware-ap-postsubmit',
      shard_index=1,
      loc=common_pb2.PLATFORM_AP,
      extra=ap_postsubmit_properties,
  )

  yield _shard_test(
      'ap-postsubmit-shard-coordinator',
      api.time.seed(1000),
      api.time.step(0),
      api.context.luci_context(
          deadline=sections_pb2.Deadline(soft_deadline=1000 + 3600 * 5)),
      api.cros_infra_config.override_builder_configs_test_data(
          ap_postsubmit_builder_configs,
          step_name='configure builder.cros_infra_config'),
      api.buildbucket.simulated_collect_output([ap_shard_one, ap_shard_two],
                                               step_name=collect_step),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ap_shard_metadata)),
      api.post_check(_check_shard_collect_timeout, 3600 * 5 - 30 * 60),
      api.post_check(post_process.MustRun,
                     'download shard artifacts.gsutil download shard 401'),
      api.post_check(post_process.MustRun,
                     'download shard artifacts.gsutil download shard 402'),
      api.post_check(post_process.MustRun,
                     'upload artifacts.merge firmware shard bundles'),
      api.post_check(post_process.MustRun,
                     'upload artifacts.set artifact_link property'),
      api.post_check(_check_artifacts_files, expected_ap_files_by_artifact),
      api.post_check(_check_board_publish_destinations,
                     expected_ap_destinations),
      api.post_check(
          post_process.LogContains,
          'publish target configs',
          'input',
          [
              '"platform": "skywalker"', '"platform": "atria"',
              '"target": "grogu"', '"target": "penghu"'
          ],
      ),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "atria/firmware-ap-postsubmit/LATEST"',
              '"object_path": "skywalker/firmware-ap-postsubmit/LATEST"'
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          [
              'AP-BUILDER', 'ANDROID-BUILDER', 'firmware_from_source',
              'ebuild_logs'
          ],
      ),
      api.post_check(post_process.DoesNotRun, 'build firmware'),
      api.post_check(post_process.DoesNotRun, 'test firmware'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(post_process.PropertyEquals, 'suite_scheduling', 'True'),
      builder='firmware-ap-postsubmit',
      loc=common_pb2.PLATFORM_AP,
      extra=ap_postsubmit_properties,
  )

  yield _shard_test(
      'ap-al-branch-shard-coordinator',
      api.cros_infra_config.override_builder_configs_test_data(
          ap_al_branch_builder_configs,
          step_name='configure builder.cros_infra_config'),
      api.buildbucket.simulated_collect_output([ap_shard_one, ap_shard_two],
                                               step_name=collect_step),
      api.step_data('reading metadata.read fw metadata',
                    api.file.read_proto(ap_shard_metadata)),
      api.post_check(post_process.MustRun, 'snoop: report_stage'),
      api.post_check(post_process.MustRun,
                     'upload artifacts.generate provenance'),
      api.post_check(post_process.MustRun, 'publish artifacts by board'),
      api.post_check(post_process.DoesNotRun, 'sending pub/sub notifications'),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "atria/firmware-ap-R160-16905.2.B/LATEST"',
              '"object_path": "atria/ANDROID-BUILDER-penghu"',
              '"object_path": "skywalker/firmware-ap-R160-16905.2.B/LATEST"',
              '"object_path": "skywalker/ANDROID-BUILDER-grogu"'
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['AP-BUILDER', 'EC-BUILDER', 'firmware_from_source', 'ebuild_logs'],
      ),
      api.post_check(post_process.PropertyEquals, 'suite_scheduling', 'True'),
      builder='firmware-ap-R160-16905.2.B-branch',
      git_repo=int_repo,
      loc=common_pb2.PLATFORM_AP,
      extra={
          'set_suite_scheduling': True,
          'avb_enabled': True,
          'gitiles_commit': {
              'host': 'chrome-internal.googlesource.com',
              'project': 'chromeos/manifest-internal',
              'ref': 'refs/heads/firmware-R160-16905.2.B',
          },
          '$chromeos/firmware_pointers': {
              'publish_builder_pointers': True
          },
      },
  )

  yield _shard_test(
      'ap-cq-shard-coordinator-skips-merge',
      api.time.seed(1000),
      api.time.step(0),
      api.context.luci_context(
          deadline=sections_pb2.Deadline(soft_deadline=1000 + 3600 * 5)),
      api.buildbucket.simulated_collect_output([ap_shard_one, ap_shard_two],
                                               step_name=collect_step),
      api.post_check(_check_shard_collect_timeout, 3600 * 5 - 5 * 60),
      api.post_check(post_process.DoesNotRun, 'setup workspace'),
      api.post_check(post_process.DoesNotRun, 'download shard artifacts'),
      api.post_check(post_process.DoesNotRun, 'publish artifacts by board'),
      builder='fw-ec-cq',
      loc=common_pb2.PLATFORM_AP,
  )

  yield test(
      'upload-ap-ui-test-results-warnings',
      api.step_data(
          'Upload AP Firmware UI test results.ui rointerop results',
          api.file.glob_paths([_AP_UI_RESULTS_RELATIVE_PATH]),
      ),
      api.step_data(
          'Upload AP Firmware UI test results.read ui rointerop results',
          api.file.read_json({
              'warn_only':
                  True,
              'counts': {
                  'passed': 1,
                  'failed': 2,
                  'skipped': 0,
                  'self_failed': 1,
                  'shipped_ro_failed': 1,
              },
              'results': [
                  {
                      'target': 'fatcat',
                      'model': 'lapis',
                      'check_name': 'self',
                      'status': 'PASS',
                      'summary': 'PASS',
                      'error_lines': [],
                  },
                  {
                      'target':
                          'fatcat',
                      'model':
                          'lapis',
                      'check_name':
                          'shipped-ro:lapis.16650.89.0.tar.bz2',
                      'status':
                          'FAIL',
                      'summary':
                          'FAIL: 339/353 case(s) failed',
                      'error_lines': [
                          "File '/tmp/bmpblk/ic_construction.bmp' not found",
                      ],
                  },
                  {
                      'target': 'atria',
                      'model': 'atria',
                      'check_name': 'build-validator',
                      'status': 'FAIL',
                      'summary': 'Failed to build validator',
                      'error_lines': ['Failed to build validator'],
                  },
              ],
          }),
      ),
      api.post_check(
          post_process.StepWarning,
          'Upload AP Firmware UI test results',
      ),
      api.post_check(
          post_process.StepTextContains,
          'Upload AP Firmware UI test results',
          ['UI RO-interop warnings: 2 failed (1 self, 1 shipped-ro)'],
      ),
      api.post_check(
          post_process.LogContains,
          'Upload AP Firmware UI test results',
          'warnings',
          [
              'fatcat/lapis shipped-ro:lapis.16650.89.0.tar.bz2',
              'ic_construction.bmp',
              'atria/atria build-validator: Failed to build validator',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'Upload AP Firmware UI test results',
          'warnings',
          ['Failed to build validator | Failed to build validator'],
      ),
      api.post_check(
          post_process.StepCommandContains,
          'Upload AP Firmware UI test results.run',
          ['--upload'],
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r'WARNING: UI RO-interop had 2 mismatches '
          r'\(1 self, 1 shipped-ro; 1 passed, 0 skipped\)\. '
          r'See Test Results tab',
      ),
      api.post_process(post_process.DropExpectation),
      input_properties={'firmware_location': common_pb2.PLATFORM_AP},
  )

  yield test(
      'upload-ap-ui-test-results-pass',
      api.step_data(
          'Upload AP Firmware UI test results.ui rointerop results',
          api.file.glob_paths([_AP_UI_RESULTS_RELATIVE_PATH]),
      ),
      api.step_data(
          'Upload AP Firmware UI test results.read ui rointerop results',
          api.file.read_json({
              'warn_only': True,
              'counts': {
                  'passed': 2,
                  'failed': 0,
                  'skipped': 1,
                  'self_failed': 0,
                  'shipped_ro_failed': 0,
              },
              'results': [],
          }),
      ),
      api.post_check(
          post_process.StepSuccess,
          'Upload AP Firmware UI test results',
      ),
      api.post_check(
          post_process.StepTextContains,
          'Upload AP Firmware UI test results',
          ['UI RO-interop: 2 passed, 1 skipped'],
      ),
      api.post_process(post_process.DropExpectation),
      input_properties={'firmware_location': common_pb2.PLATFORM_AP},
  )

  yield test(
      'upload-ap-ui-test-results-fail',
      api.step_data(
          'Upload AP Firmware UI test results.ui rointerop results',
          api.file.glob_paths([_AP_UI_RESULTS_RELATIVE_PATH]),
      ),
      api.step_data(
          'Upload AP Firmware UI test results.read ui rointerop results',
          api.file.read_json({
              'warn_only':
                  True,
              'counts': {
                  'passed': 0,
                  'failed': 1,
                  'skipped': 0,
                  'self_failed': 0,
                  'shipped_ro_failed': 1,
              },
              'results': [{
                  'target': 'fatcat',
                  'model': 'lapis',
                  'check_name': 'shipped-ro:lapis.16650.89.0.tar.bz2',
                  'status': 'FAIL',
                  'summary': 'FAIL',
                  'error_lines': [],
              }],
          }),
      ),
      api.step_data('Upload AP Firmware UI test results.run', retcode=1),
      api.post_check(
          post_process.StepFailure,
          'Upload AP Firmware UI test results',
      ),
      api.post_check(
          post_process.StepTextContains,
          'Upload AP Firmware UI test results',
          ['Failed to upload test results'],
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r'ResultDB upload failed; see Upload AP Firmware UI test results '
          r'warnings log\.',
      ),
      api.post_process(post_process.DropExpectation),
      input_properties={'firmware_location': common_pb2.PLATFORM_AP},
  )

  yield test(
      'upload-ap-ui-test-results-read-error',
      api.step_data(
          'Upload AP Firmware UI test results.ui rointerop results',
          api.file.glob_paths([_AP_UI_RESULTS_RELATIVE_PATH]),
      ),
      api.step_data(
          'Upload AP Firmware UI test results.read ui rointerop results',
          retcode=1,
      ),
      api.post_check(
          post_process.StepFailure,
          'Upload AP Firmware UI test results',
      ),
      api.post_check(
          post_process.StepTextContains,
          'Upload AP Firmware UI test results',
          ['Failed to read UI test results'],
      ),
      api.post_check(
          post_process.DoesNotRun,
          'Upload AP Firmware UI test results.run',
      ),
      api.post_process(post_process.DropExpectation),
      input_properties={'firmware_location': common_pb2.PLATFORM_AP},
  )

  yield test(
      'upload-ap-ui-test-results-malformed-json',
      api.step_data(
          'Upload AP Firmware UI test results.ui rointerop results',
          api.file.glob_paths([_AP_UI_RESULTS_RELATIVE_PATH]),
      ),
      api.step_data(
          'Upload AP Firmware UI test results.read ui rointerop results',
          api.file.read_json(['not-a-dict']),
      ),
      api.post_check(
          post_process.StepSuccess,
          'Upload AP Firmware UI test results',
      ),
      api.post_check(
          post_process.StepTextContains,
          'Upload AP Firmware UI test results',
          ['UI RO-interop: 0 passed, 0 skipped'],
      ),
      api.post_process(post_process.DropExpectation),
      input_properties={'firmware_location': common_pb2.PLATFORM_AP},
  )

  ui_shard_1 = api.buildbucket.ci_build_message(build_id=301, status='SUCCESS')
  ui_shard_1.output.properties.update({
      'ui_rointerop_summary': {
          'passed': 2,
          'failed': 1,
          'skipped': 0,
          'self_failed': True,
          'shipped_ro_failed': 0,
          'warnings': ['fatcat/lapis self: FAIL'],
          'omitted_warnings': 0,
      },
  })
  ui_shard_2 = api.buildbucket.ci_build_message(build_id=302, status='SUCCESS')
  ui_shard_2.output.properties.update({
      'ui_rointerop_summary': {
          'passed': 2,
          'failed': 2,
          'skipped': 1,
          'self_failed': 0,
          'shipped_ro_failed': 2,
          'warnings': ['atria/atria shipped-ro:atria.16868.0.0.tar.bz2: FAIL'],
          'omitted_warnings': 3,
      },
  })

  yield test(
      'dynamic-shard-fanout-ap-ui-warnings',
      api.buildbucket.simulated_collect_output(
          [ui_shard_1, ui_shard_2],
          step_name='schedule and wait for shards.collect shard builds',
      ),
      api.post_check(
          post_process.StepWarning,
          'schedule and wait for shards.UI RO-interop warnings',
      ),
      api.post_check(
          post_process.StepWarning,
          'schedule and wait for shards',
      ),
      api.post_check(
          post_process.LogContains,
          'schedule and wait for shards.UI RO-interop warnings',
          'warnings',
          [
              'fatcat/lapis self: FAIL',
              'atria/atria shipped-ro:atria.16868.0.0.tar.bz2: FAIL',
              '(+3 more; see Test Results tab)',
          ],
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r'WARNING: UI RO-interop had 3 mismatches '
          r'\(0 self, 2 shipped-ro; 4 passed, 1 skipped\)',
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder='fw-ec-cq',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_AP,
          'shard_count': 2,
          'shard_index': 0,
      },
  )

  yield test(
      'dynamic-shard-fanout-ap-ui-warnings-with-shard-failure',
      api.buildbucket.simulated_collect_output(
          [ui_shard_2, b_fail],
          step_name='schedule and wait for shards.collect shard builds',
      ),
      api.post_check(
          post_process.StepWarning,
          'schedule and wait for shards.UI RO-interop warnings',
      ),
      api.post_check(
          post_process.StepFailure,
          'schedule and wait for shards',
      ),
      api.post_process(post_process.DropExpectation),
      cq=True,
      dry_run=True,
      builder='fw-ec-cq',
      input_properties={
          'firmware_location': common_pb2.PLATFORM_AP,
          'shard_count': 2,
          'shard_index': 0,
      },
      status='FAILURE',
  )
