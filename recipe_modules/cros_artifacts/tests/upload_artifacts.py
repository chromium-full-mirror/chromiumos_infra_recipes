# Copyright 2020 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

# pylint: disable=missing-module-docstring
# TODO(b/303696694): Add a simple docstring here.

from PB.chromite.api.sysroot import Sysroot
from PB.chromiumos.builder_config import BuilderConfig
from PB.chromiumos.common import BuildTarget
from recipe_engine import post_process

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/properties',
    'cros_artifacts',
    'cros_build_api',
]


def RunSteps(api):
  config = BuilderConfig()
  gs_bucket = api.properties.get('gs_bucket',
                                 config.artifacts.artifacts_gs_bucket)

  api.cros_artifacts.upload_artifacts(
      'builder', config.id.type, gs_bucket,
      artifacts_info=config.artifacts.artifacts_info,
      sysroot=Sysroot(path='/build/target',
                      build_target=BuildTarget(name='target')))


def GenTests(api):
  artifacts_response = '''{
  "artifacts": {
    "sysroot": {
      "artifacts": [
        {
          "artifactType": 32,
          "paths": [
            {
              "location": 2,
              "path": "[CLEANUP]/artifacts_tmp_1/debug.tgz"
            }
          ]
        }
      ]
    }
  }
}'''

  yield api.test(
      'basic',
      api.post_check(post_process.DoesNotRun, 'upload artifacts.gsutil rsync'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          '{}'))

  yield api.test(
      'chromeos-image-archive-disables-parallel-upload',
      api.properties(gs_bucket='chromeos-image-archive'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          artifacts_response),
      api.post_check(post_process.MustRun, 'upload artifacts.gsutil rsync'),
      api.post_check(
          post_process.StepCommandDoesNotContain,
          'upload artifacts.gsutil rsync',
          ['GSUtil:parallel_composite_upload_threshold=50M'],
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'other-bucket-enables-parallel-upload',
      api.properties(gs_bucket='artifacts_gs_bucket'),
      api.cros_build_api.set_api_return(
          'upload artifacts.call artifacts service', 'ArtifactsService/Get',
          artifacts_response),
      api.post_check(post_process.MustRun, 'upload artifacts.gsutil rsync'),
      api.post_check(
          post_process.StepCommandContains,
          'upload artifacts.gsutil rsync',
          ['GSUtil:parallel_composite_upload_threshold=50M'],
      ),
      api.post_process(post_process.DropExpectation),
  )
