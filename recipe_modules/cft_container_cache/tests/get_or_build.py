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
]

_GCS_LIST_STEP = 'cached container info from gcs.attempt-1.gsutil list'
_GCS_STARTED_STEP = 'update test service container build progress as: started'
_GCS_COMPLETED_STEP = (
    'update test service container build progress as: completed')
_GCS_URI = ('gs://chromeos-image-archive/cft-container-json/cq/private/'
            'led-launch-00000000-0000-0000-0000-000000001337/0.json')
_GCS_CAT_STEP = (
    'cached container info from gcs.attempt-1.'
    f'reading cached container info from gs path: {_GCS_URI}.gsutil cat')


def _sample_response():
  return BuildTestServiceContainersResponse(results=[
      TestServiceContainerBuildResult(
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
      ),
  ])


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
  expected = _sample_response()

  def _build():
    built.append(True)
    return expected

  got = api.cft_container_cache.get_or_build(config, _build)
  api.assertions.assertEqual(got, expected)
  api.assertions.assertEqual(bool(built), api.properties.get('expect_build'))


def GenTests(api):
  completed_json = json_format.MessageToDict(_sample_response())
  completed_json['status'] = 'completed'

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
      api.properties(expect_build=False),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.step_data(_GCS_LIST_STEP, stdout=api.raw_io.output_text(_GCS_URI)),
      api.step_data(
          _GCS_CAT_STEP,
          stdout=api.raw_io.output_text(api.json.dumps(completed_json))),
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
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15869.0.0'),
      api.post_check(post_process.DoesNotRun, 'cached container info from gcs'),
      api.post_process(post_process.DropExpectation),
  )
