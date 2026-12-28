# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for CftContainerCacheApi.get_or_build()."""

from google.protobuf import json_format

from PB.chromite.api.test import BuildTestServiceContainersResponse
from PB.chromite.api.test import TestServiceContainerBuildResult
from PB.chromiumos.build.api.container_metadata import ContainerImageInfo
from PB.chromiumos.build.api.container_metadata import GcrRepository
from PB.chromiumos.builder_config import BuilderConfig
from recipe_engine import post_process

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/buildbucket',
    'recipe_engine/json',
    'recipe_engine/properties',
    'recipe_engine/raw_io',
    'recipe_engine/time',
    'cft_container_cache',
    'cros_version',
    'test_util',
]

_PARENT_ID = 8766842719767962417
_CURRENT_ID = 8945511751514863184
_CQ_SA = 'chromeos-cq@chromeos-bot.iam.gserviceaccount.com'
_ADD_TAG_STEP = 'buildbucket.add_tags_to_current_build'
_STARTED_STEP = 'publish container cache status: started'
_COMPLETED_STEP = 'publish container cache status: completed'
_GCS_LIST_STEP = 'cached container info from gcs.attempt-1.gsutil list'
_GCS_STARTED_STEP = 'update test service container build progress as: started'
_GCS_COMPLETED_STEP = (
    'update test service container build progress as: completed')
_GCS_URI = ('gs://chromeos-image-archive/cft-container-json/cq/private/'
            'led-launch-00000000-0000-0000-0000-000000001337/0.json')
_GCS_CAT_STEP = (
    'cached container info from gcs.attempt-1.'
    f'reading cached container info from gs path: {_GCS_URI}.gsutil cat')


def _sample_response(kind='success'):
  if kind == 'empty':
    return BuildTestServiceContainersResponse()
  if kind == 'unset':
    return BuildTestServiceContainersResponse(
        results=[TestServiceContainerBuildResult(name='cros-dut')])
  if kind == 'failure':
    result = TestServiceContainerBuildResult(
        name='cros-dut',
        failure=TestServiceContainerBuildResult.Failure(
            error_message='docker push failed'),
    )
  else:
    result = TestServiceContainerBuildResult(
        name='cros-dut',
        success=TestServiceContainerBuildResult.Success(
            image_info=ContainerImageInfo(
                name='cros-dut',
                digest='abcdef1234567890',
                repository=GcrRepository(
                    hostname='us-docker.pkg.dev',
                    project='cros-registry/test-services',
                ),
            )),
    )
  return BuildTestServiceContainersResponse(results=[result])


def RunSteps(api):
  config = BuilderConfig(
      id=BuilderConfig.Id(
          type=(BuilderConfig.Id.CQ if api.properties
                .get('cq', True) else BuilderConfig.Id.POSTSUBMIT)),
      general=BuilderConfig.General(
          manifest=(BuilderConfig.General.PUBLIC if api.properties
                    .get('public', False) else BuilderConfig.General.PRIVATE)),
  )
  built = []
  expected = _sample_response(api.properties.get('response_kind', 'success'))

  def _build():
    built.append(True)
    return expected

  got = api.cft_container_cache.get_or_build(config, _build)
  api.assertions.assertEqual(got, expected)
  api.assertions.assertEqual(bool(built), api.properties.get('expect_build'))


def GenTests(api):
  completed_json = json_format.MessageToDict(_sample_response())
  completed_json['status'] = 'completed'
  completed_payload = {
      'status': 'completed',
      'response': json_format.MessageToDict(_sample_response()),
  }

  def _current_build(
      ancestor_ids=(_PARENT_ID,), sa=_CQ_SA, on_backend=True,
      bad_backend_sa=False, infra_led_shadow=None):
    msg = api.test_util.test_build(
        builder='atlas-cq',
        bucket='cq',
        build_id=_CURRENT_ID,
        on_backend=on_backend,
        ancestor_ids=list(ancestor_ids),
    ).message
    if infra_led_shadow:
      msg.infra.led.shadowed_bucket = infra_led_shadow
    if bad_backend_sa:
      msg.infra.swarming.task_service_account = ''
      msg.infra.backend.config['service_account'] = True
    elif sa is None:
      msg.infra.swarming.task_service_account = ''
      if 'service_account' in msg.infra.backend.config:
        del msg.infra.backend.config['service_account']
    else:
      api.buildbucket.update_backend_service_account(msg, sa)
    return api.buildbucket.build(msg)

  for name, bucket, builder, cq, public, expected_prefix in [
      (
          'gcs-miss-staging-cq-public',
          'staging',
          'staging-amd64-generic-cq',
          True,
          True,
          'gs://staging-chromeos-image-archive/cft-container-json/cq/public/',
      ),
      (
          'gcs-miss-non-cq-private',
          'postsubmit',
          'eve-android-uprev',
          False,
          False,
          'gs://chromeos-image-archive/cft-container-json/private/',
      ),
      (
          'gcs-miss-cq-public',
          'cq',
          'amd64-generic-cq',
          True,
          True,
          'gs://chromeos-image-archive/cft-container-json/cq/public/',
      ),
  ]:
    expected_dir = (
        f'{expected_prefix}led-launch-00000000-0000-0000-0000-000000001337')
    yield api.test(
        name,
        api.buildbucket.generic_build(bucket=bucket, builder=builder),
        api.properties(expect_build=True, cq=cq, public=public),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.step_data(_GCS_LIST_STEP, stdout=api.raw_io.output_text('')),
        api.post_check(
            post_process.StepCommandContains,
            _GCS_LIST_STEP,
            [expected_dir],
        ),
        api.post_check(
            post_process.LogContains,
            _GCS_STARTED_STEP,
            'gs upload path',
            [f'{expected_dir}/8945511751514863184.json'],
        ),
        api.post_check(
            post_process.LogContains,
            _GCS_COMPLETED_STEP,
            'gs upload path',
            [f'{expected_dir}/8945511751514863184.json'],
        ),
        api.post_process(post_process.DropExpectation),
    )

  yield api.test(
      'gcs-hit-skips-build',
      _current_build(),
      api.properties(expect_build=False),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.step_data(_GCS_LIST_STEP, stdout=api.raw_io.output_text(_GCS_URI)),
      api.step_data(
          _GCS_CAT_STEP,
          stdout=api.raw_io.output_text(api.json.dumps(completed_json))),
      api.post_check(post_process.DoesNotRun, _ADD_TAG_STEP),
      api.post_check(post_process.DoesNotRun, _STARTED_STEP),
      api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'gcs-incomplete-and-list-error-timeout',
      api.properties(expect_build=True),
      api.time.step(2),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.step_data(_GCS_LIST_STEP, stdout=api.raw_io.output_text(_GCS_URI)),
      api.step_data(
          _GCS_CAT_STEP,
          stdout=api.raw_io.output_text(api.json.dumps({'status': 'started'}))),
      api.step_data('cached container info from gcs.attempt-2.gsutil list',
                    retcode=2),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'unsupported-version-skips-cache',
      _current_build(),
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15869.0.0'),
      api.post_check(post_process.DoesNotRun, 'cached container info from gcs'),
      api.post_check(post_process.DoesNotRun, _ADD_TAG_STEP),
      api.post_check(post_process.DoesNotRun, _STARTED_STEP),
      api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
      api.post_process(post_process.DropExpectation),
  )

  for name, public, on_backend, expected_scope in [
      ('bb-producer-public', True, True, 'public'),
      ('bb-producer-private-swarming-sa', False, False, 'private'),
  ]:
    yield api.test(
        name,
        _current_build(on_backend=on_backend),
        api.properties(expect_build=True, public=public),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.post_check(lambda check, steps, scope=expected_scope: check(steps[
            _ADD_TAG_STEP].output_properties.get(
                '$recipe_engine/buildbucket/runtime-tags', {}).get(
                    'cft_container_cache') == [scope])),
        api.post_check(post_process.MustRun, _STARTED_STEP),
        api.post_check(post_process.PropertyEquals, 'cft_container_cache',
                       completed_payload),
        api.post_process(post_process.DropExpectation),
    )

  for response_kind in ('failure', 'empty', 'unset'):
    yield api.test(
        f'bb-producer-{response_kind}-not-published',
        _current_build(),
        api.properties(expect_build=True, response_kind=response_kind),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.post_check(post_process.MustRun, _STARTED_STEP),
        api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
        api.post_process(post_process.DropExpectation),
    )

  for name, build_kwargs, extra_props in [
      ('bb-skip-empty-ancestors', {
          'ancestor_ids': [],
      }, {}),
      ('bb-skip-led-shadow', {}, {
          '$recipe_engine/led': {
              'shadowed_bucket': 'cq',
          },
      }),
      ('bb-skip-led-swarming', {}, {
          '$recipe_engine/led': {
              'led_run_id': 'led-123',
          },
      }),
      ('bb-skip-infra-led-shadow', {
          'infra_led_shadow': 'cq',
      }, {}),
      ('bb-skip-empty-sa', {
          'sa': None,
      }, {}),
      ('bb-skip-non-string-sa', {
          'bad_backend_sa': True,
      }, {}),
  ]:
    yield api.test(
        name,
        _current_build(**build_kwargs),
        api.properties(expect_build=True, **extra_props),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.post_check(post_process.DoesNotRun, _ADD_TAG_STEP),
        api.post_check(post_process.DoesNotRun, _STARTED_STEP),
        api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
        api.post_process(post_process.DropExpectation),
    )
