# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Recipe that executes ChromeOS EC hardware tests on Dagwood test fixtures."""

import re

from google.protobuf import json_format

from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb2
from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2
from PB.recipes.chromeos.test_dagwood_firmware import TestDagwoodFirmwareProperties
from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeApi
from recipe_engine.recipe_api import StepFailure
from recipe_engine.recipe_test_api import RecipeTestApi

DEPS = [
    'recipe_engine/buildbucket',
    'recipe_engine/cipd',
    'recipe_engine/json',
    'recipe_engine/path',
    'recipe_engine/properties',
    'recipe_engine/raw_io',
    'recipe_engine/resultdb',
    'recipe_engine/step',
]

PROPERTIES = TestDagwoodFirmwareProperties

_CROSFLEET_CIPD_PACKAGE = 'chromiumos/infra/crosfleet/${platform}'
_LEASE_ID_RE = re.compile(r'Internal Scheduke lease ID.*?:\s*(\d+)')
_DUT_HOSTNAME_RE = re.compile(r'^DUT_HOSTNAME=(\S+)$', re.MULTILINE)


def _parse_lease_output(stdout: str):
  """Extracts (lease_id, dut_hostname) from `crosfleet dut lease` stdout."""
  lease_match = _LEASE_ID_RE.search(stdout or '')
  host_match = _DUT_HOSTNAME_RE.search(stdout or '')
  lease_id = lease_match.group(1) if lease_match else ''
  dut_hostname = host_match.group(1) if host_match else ''
  return lease_id, dut_hostname


def _run_orchestrator(api: RecipeApi,
                      properties: TestDagwoodFirmwareProperties):
  """Acquires a Scheduke lease, runs the pinned worker build, and abandons."""
  pool = properties.lease_pool or 'ec-dagwood'
  board = properties.lease_board or 'dagwood'
  model = properties.lease_model
  lease_minutes = properties.lease_minutes or 120
  cipd_ref = properties.crosfleet_cipd_ref or 'prod'

  with api.step.nest('install crosfleet'):
    crosfleet_dir = api.path.cleanup_dir / 'crosfleet'
    pkgs = api.cipd.EnsureFile()
    pkgs.add_package(_CROSFLEET_CIPD_PACKAGE, cipd_ref)
    api.cipd.ensure(crosfleet_dir, pkgs)
    crosfleet_bin = crosfleet_dir / 'crosfleet'

  lease_id = ''
  dut_hostname = ''
  primary_error = None

  try:
    with api.step.nest('lease dagwood devboard') as lease_pres:
      lease_cmd = [
          crosfleet_bin,
          'dut',
          'lease',
          '-pool',
          pool,
          '-board',
          board,
          '-minutes',
          str(lease_minutes),
          '-reason',
          'dagwood nightly',
      ]
      if model:
        lease_cmd.extend(['-model', model])

      try:
        step_res = api.step(
            'crosfleet dut lease',
            lease_cmd,
            stdout=api.raw_io.output_text(add_output_log=True),
            step_test_data=lambda: api.raw_io.test_api.stream_output_text(
                'Internal Scheduke lease ID (can be used for cancellation): '
                '118840352\n'
                'DUT_HOSTNAME=satlab-0wgatfqi22088091-dagwood-1\n'),
        )
        lease_id, dut_hostname = _parse_lease_output(step_res.stdout)
      except StepFailure:
        active = api.step.active_result
        if active and active.stdout:
          lease_id, _ = _parse_lease_output(active.stdout)
        raise

      if not dut_hostname:
        raise StepFailure(
            'crosfleet dut lease succeeded without printing DUT_HOSTNAME')
      lease_pres.step_text = f'{dut_hostname} (lease {lease_id or "unknown"})'

    worker_props = TestDagwoodFirmwareProperties(
        platform=list(properties.platform),
        test_path=list(properties.test_path),
        test_scenario=list(properties.test_scenario),
        extra_args=list(properties.extra_args),
        skip_update=properties.skip_update,
        skip_dagwood_firmware_update=properties.skip_dagwood_firmware_update,
        builder_name=(properties.builder_name or
                      api.buildbucket.build.builder.builder),
    )

    with api.step.nest('run dagwood worker') as worker_pres:
      # ChromeOSSkylab marks `dut_name` as an informational-only dimension in
      # chromeos-swarming/pools.cfg, so Swarming RBE rejects tasks requesting
      # it. Pin to the schedulable Swarming bot `id` (`crossk-<dut_hostname>`).
      bot_id = (
          dut_hostname
          if dut_hostname.startswith('crossk-') else f'crossk-{dut_hostname}')
      req = api.buildbucket.schedule_request(
          project=api.buildbucket.build.builder.project or 'chromeos',
          bucket=api.buildbucket.build.builder.bucket or 'test_runner',
          builder=properties.worker_builder,
          properties=json_format.MessageToDict(
              worker_props, preserving_proto_field_name=True),
          dimensions=[
              common_pb2.RequestedDimension(key='id', value=bot_id),
          ],
          gitiles_commit=(api.buildbucket.gitiles_commit
                          if api.buildbucket.gitiles_commit.id else None),
          as_shadow_if_parent_is_led=True,
          led_inherit_parent=True,
      )
      child_build = api.buildbucket.run(
          [req],
          timeout=lease_minutes * 60,
          step_name=f'run {properties.worker_builder} on {dut_hostname}',
      )[0]
      if child_build.id:
        worker_pres.links[f'Worker build ({dut_hostname})'] = (
            f'https://ci.chromium.org/ui/b/{child_build.id}')
      if child_build.output.gitiles_commit.id:
        api.buildbucket.set_output_gitiles_commit(
            child_build.output.gitiles_commit)
      if child_build.status != common_pb2.SUCCESS:
        worker_pres.status = api.step.FAILURE
        raise StepFailure(
            f'Worker build {child_build.id} on {dut_hostname} failed '
            f'(status={common_pb2.Status.Name(child_build.status)})')
  except Exception as e:
    primary_error = e
    raise
  finally:
    if lease_id:
      with api.step.nest('release dagwood lease'):
        try:
          api.step(
              'crosfleet dut abandon',
              [
                  crosfleet_bin,
                  'dut',
                  'abandon',
                  '-lease-ids',
                  lease_id,
                  '-reason',
                  'dagwood nightly done',
              ],
          )
        except StepFailure:
          if primary_error is None:
            raise


def RunSteps(api: RecipeApi, properties: TestDagwoodFirmwareProperties):
  # This recipe supports two LUCI invocation modes:
  # 1. Orchestrator mode (worker_builder set): used by the updated GCE nightly
  #    builders to acquire an exclusive Scheduke lease via crosfleet, trigger
  #    the Satlab worker builder pinned to the leased DUT's Swarming bot id,
  #    and release the lease on exit.
  # 2. Direct / worker mode (worker_builder unset): used both by the Satlab
  #    worker builder (ec-dagwood-worker) and by legacy LUCI builders scheduled
  #    directly on Satlab bots prior to the orchestrator migration.
  if properties.worker_builder:
    _run_orchestrator(api, properties)
    return

  with api.step.nest('dagwood hardware test') as pres:
    cmd = [
        'vpython3',
        api.resource('runner.py'),
    ]
    platforms = list(properties.platform) or ['realtek/rts5912']
    for p in platforms:
      cmd.extend(['--platform', p])

    for tp in properties.test_path:
      cmd.extend(['--test-path', tp])

    for ts in properties.test_scenario:
      cmd.extend(['--test-scenario', ts])

    for arg in properties.extra_args:
      cmd.append(f'--extra-args={arg}')

    if properties.skip_update:
      cmd.append('--skip-update')

    if properties.skip_dagwood_firmware_update:
      cmd.append('--skip-dagwood-firmware-update')

    if api.buildbucket.gitiles_commit.id:
      cmd.extend(['--manifest-commit', api.buildbucket.gitiles_commit.id])

    builder_name = (
        properties.builder_name or api.buildbucket.build.builder.builder)
    if builder_name:
      cmd.extend(['--builder-name', builder_name])

    cmd.extend(['--output-json', api.json.output()])

    base_variant = {'build_target': ','.join(platforms)}
    if api.resultdb.enabled:
      cmd = api.resultdb.wrap(cmd, base_variant=base_variant)

    try:
      step_res = api.step(
          'execute tests',
          cmd,
          step_test_data=lambda: api.json.test_api.output({
              'passed': 12,
              'failed': 0,
              'skipped': 0,
              'total': 12,
              'exit_code': 0,
              'manifest_commit': {
                  'host': 'chromium.googlesource.com',
                  'project': 'chromiumos/manifest',
                  'ref': 'refs/heads/snapshot',
                  'id': '23c64253d5512a17eeca761cc6e7317c2d443e35',
                  'position': 88722,
              },
          }),
      )
      summary = step_res.json.output or {}
      pres.step_text = (f"Passed: {summary.get('passed', 0)}, "
                        f"Failed: {summary.get('failed', 0)}, "
                        f"Skipped: {summary.get('skipped', 0)} "
                        f"(Total: {summary.get('total', 0)})")
      if api.buildbucket.build.id:
        b_id = api.buildbucket.build.id
        pres.links['Milo Test Results (All)'] = (
            f"https://ci.chromium.org/ui/b/{b_id}/test-results?q=ExactID%3A*")
      mc = summary.get('manifest_commit')
      if mc and mc.get('id'):
        api.buildbucket.set_output_gitiles_commit(
            common_pb2.GitilesCommit(
                host=mc.get('host', 'chromium.googlesource.com'),
                project=mc.get('project', 'chromiumos/manifest'),
                ref=mc.get('ref', 'refs/heads/snapshot'),
                id=mc['id'],
                position=mc.get('position', 0),
            ))
    except StepFailure as e:
      step_res = api.step.active_result
      summary = (step_res.json.output
                 if step_res and step_res.json else None) or {}
      mc = summary.get('manifest_commit')
      if mc and mc.get('id'):
        api.buildbucket.set_output_gitiles_commit(
            common_pb2.GitilesCommit(
                host=mc.get('host', 'chromium.googlesource.com'),
                project=mc.get('project', 'chromiumos/manifest'),
                ref=mc.get('ref', 'refs/heads/snapshot'),
                id=mc['id'],
                position=mc.get('position', 0),
            ))
      pres.status = api.step.FAILURE
      pres.step_text = f"Dagwood test run failed: {e}"
      raise


def GenTests(api: RecipeTestApi):
  yield api.test(
      'basic',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['realtek/rts5912'],
              test_path=['zephyr/test/ec-aic'],
              test_scenario=['aic.i2c'],
              extra_args=['--sram'],
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='firmware',
                               builder='ec-dagwood-nightly'),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'default_options',
      api.properties(TestDagwoodFirmwareProperties()),
      api.buildbucket.ci_build(project='chromeos', bucket='firmware',
                               builder='ec-dagwood-nightly'),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'skip_updates',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              skip_update=True,
              skip_dagwood_firmware_update=True,
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='firmware',
                               builder='ec-dagwood-nightly'),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'test_failure',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['realtek/rts5912'],
              test_path=['zephyr/test/ec-aic'],
              test_scenario=['aic.i2c'],
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='firmware',
                               builder='ec-dagwood-nightly'),
      api.step_data(
          'dagwood hardware test.execute tests',
          api.json.output({
              'passed': 10,
              'failed': 2,
              'skipped': 0,
              'total': 12,
              'exit_code': 1,
              'manifest_commit': {
                  'host': 'chromium.googlesource.com',
                  'project': 'chromiumos/manifest',
                  'ref': 'refs/heads/snapshot',
                  'id': '23c64253d5512a17eeca761cc6e7317c2d443e35',
                  'position': 88722,
              },
          }),
          retcode=1,
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'worker_builder_name_override',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              builder_name='ec-dagwood-ite-nightly',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-worker'),
      api.post_process(
          post_process.StepCommandContains,
          'dagwood hardware test.execute tests',
          ['--builder-name', 'ec-dagwood-ite-nightly'],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'orchestrator_success',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              extra_args=['--sram'],
              worker_builder='ec-dagwood-worker',
              lease_pool='ec-dagwood',
              lease_board='dagwood',
              lease_model='it82002aw',
              lease_minutes=120,
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.buildbucket.simulated_collect_output(
          [
              build_pb2.Build(
                  id=8922054662172514000,
                  status=common_pb2.SUCCESS,
                  output=build_pb2.Build.Output(
                      gitiles_commit=common_pb2.GitilesCommit(
                          host='chromium.googlesource.com',
                          project='chromiumos/manifest',
                          ref='refs/heads/snapshot',
                          id='23c64253d5512a17eeca761cc6e7317c2d443e35',
                          position=88722,
                      )),
              ),
          ],
          step_name=('run dagwood worker.run ec-dagwood-worker on '
                     'satlab-0wgatfqi22088091-dagwood-1.collect'),
      ),
      api.post_process(
          post_process.StepCommandContains,
          'lease dagwood devboard.crosfleet dut lease',
          ['-pool', 'ec-dagwood', '-board', 'dagwood'],
      ),
      api.post_process(
          post_process.StepCommandContains,
          'lease dagwood devboard.crosfleet dut lease',
          ['-model', 'it82002aw'],
      ),
      api.post_process(
          post_process.StepCommandContains,
          'release dagwood lease.crosfleet dut abandon',
          ['-lease-ids', '118840352'],
      ),
      api.post_process(
          post_process.LogContains,
          'run dagwood worker.run ec-dagwood-worker on '
          'satlab-0wgatfqi22088091-dagwood-1.schedule',
          'request',
          [
              '"key": "id"',
              '"value": "crossk-satlab-0wgatfqi22088091-dagwood-1"',
          ],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  led_shadow_build = api.buildbucket.ci_build_message(
      project='chromeos',
      bucket='test_runner.shadow',
      builder='ec-dagwood-ite-nightly',
  )
  led_shadow_build.input.properties['$recipe_engine/led'] = {
      'shadowed_bucket': 'test_runner',
  }

  yield api.test(
      'orchestrator_led_shadow',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              extra_args=['--sram'],
              worker_builder='ec-dagwood-worker',
              lease_pool='ec-dagwood',
              lease_board='dagwood',
              lease_model='it82002aw',
              lease_minutes=15,
          )),
      api.buildbucket.build(led_shadow_build),
      api.buildbucket.simulated_collect_output(
          [
              build_pb2.Build(
                  id=8922054662172514000,
                  status=common_pb2.SUCCESS,
              ),
          ],
          step_name=('run dagwood worker.run ec-dagwood-worker on '
                     'satlab-0wgatfqi22088091-dagwood-1.collect'),
      ),
      api.post_process(
          post_process.LogContains,
          'run dagwood worker.run ec-dagwood-worker on '
          'satlab-0wgatfqi22088091-dagwood-1.schedule',
          'request',
          [
              '"bucket": "test_runner"',
              '"inheritFromParent": true',
              '"key": "id"',
              '"value": "crossk-satlab-0wgatfqi22088091-dagwood-1"',
          ],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'orchestrator_worker_failure_still_abandons',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              worker_builder='ec-dagwood-worker',
              lease_model='it82002aw',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.buildbucket.simulated_collect_output(
          [
              build_pb2.Build(
                  id=8922054662172514000,
                  status=common_pb2.FAILURE,
              ),
          ],
          step_name=('run dagwood worker.run ec-dagwood-worker on '
                     'satlab-0wgatfqi22088091-dagwood-1.collect'),
      ),
      api.post_process(
          post_process.StepCommandContains,
          'release dagwood lease.crosfleet dut abandon',
          ['-lease-ids', '118840352'],
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'orchestrator_lease_failure_with_id_still_abandons',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              worker_builder='ec-dagwood-worker',
              lease_model='it82002aw',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.step_data(
          'lease dagwood devboard.crosfleet dut lease',
          api.raw_io.stream_output_text(
              'Internal Scheduke lease ID (can be used for cancellation): '
              '118840352\n'),
          retcode=1,
      ),
      api.post_process(
          post_process.StepCommandContains,
          'release dagwood lease.crosfleet dut abandon',
          ['-lease-ids', '118840352'],
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'orchestrator_missing_hostname',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              worker_builder='ec-dagwood-worker',
              lease_model='it82002aw',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.step_data(
          'lease dagwood devboard.crosfleet dut lease',
          api.raw_io.stream_output_text(
              'Internal Scheduke lease ID (can be used for cancellation): '
              '118840352\n'),
      ),
      api.post_process(
          post_process.StepCommandContains,
          'release dagwood lease.crosfleet dut abandon',
          ['-lease-ids', '118840352'],
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'orchestrator_abandon_failure_after_success',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              worker_builder='ec-dagwood-worker',
              lease_model='it82002aw',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.buildbucket.simulated_collect_output(
          [
              build_pb2.Build(
                  id=8922054662172514000,
                  status=common_pb2.SUCCESS,
              ),
          ],
          step_name=('run dagwood worker.run ec-dagwood-worker on '
                     'satlab-0wgatfqi22088091-dagwood-1.collect'),
      ),
      api.step_data(
          'release dagwood lease.crosfleet dut abandon',
          retcode=1,
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'orchestrator_abandon_failure_does_not_mask_worker_failure',
      api.properties(
          TestDagwoodFirmwareProperties(
              platform=['it8xxx2/it82002aw'],
              worker_builder='ec-dagwood-worker',
              lease_model='it82002aw',
          )),
      api.buildbucket.ci_build(project='chromeos', bucket='test_runner',
                               builder='ec-dagwood-ite-nightly'),
      api.buildbucket.simulated_collect_output(
          [
              build_pb2.Build(
                  id=8922054662172514000,
                  status=common_pb2.FAILURE,
              ),
          ],
          step_name=('run dagwood worker.run ec-dagwood-worker on '
                     'satlab-0wgatfqi22088091-dagwood-1.collect'),
      ),
      api.step_data(
          'release dagwood lease.crosfleet dut abandon',
          retcode=1,
      ),
      api.post_process(post_process.StatusFailure),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )
