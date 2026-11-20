# Copyright 2021 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

# pylint: disable=missing-module-docstring
# TODO(b/303696694): Add a simple docstring here.

from recipe_engine import post_process

DEPS = [
    'recipe_engine/swarming',
    'build_menu',
    'cros_build_api',
]



def RunSteps(api):
  with api.build_menu.configure_builder() as config, \
      api.build_menu.setup_workspace_and_chroot():
    api.build_menu.upload_artifacts(config=config, upload_coverage=True)


def GenTests(api):

  yield api.build_menu.test(
      'basic',
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts', data=(
              '{"artifacts": {"artifacts": [{"artifact_type":"FIRMWARE_LCOV",'
              '"paths": [{"path":"[CLEANUP]/artifacts_tmp_1/coverage.tbz2","location":2}],'
              '"location": "PLATFORM_EC"}]}}')),
      api.post_check(
          post_process.MustRun,
          'upload artifacts.upload code coverage data (firmware lcov)'),
      cq=True, builder='fw-ec-cq')

  def check_postsubmit_merger_props(check, steps):
    step = steps[
        'upload artifacts.upload code coverage data (firmware lcov).Set merger properties']
    abs_cov = step.output_properties['merger_absolute_coverage']
    check(len(abs_cov) == 1)
    check(abs_cov[0]['CovType'] == 'LCOV')
    check(abs_cov[0]['CovPaths'] == [
        'gs://chromeos-image-archive/fw-ec-postsubmit/'
        'R99-1234.56.0-101-8945511751514863184/coverage/abcd1234/.json'
    ])

  yield api.build_menu.test(
      'postsubmit',
      api.cros_build_api.set_api_return(
          'upload artifacts', 'FirmwareService/BundleFirmwareArtifacts', data=(
              '{"artifacts": {"artifacts": [{"artifact_type":"FIRMWARE_LCOV",'
              '"paths": [{"path":"[CLEANUP]/artifacts_tmp_1/coverage.tbz2","location":2}],'
              '"location": "PLATFORM_EC"}]}}')),
      api.post_check(
          post_process.MustRun,
          'upload artifacts.upload code coverage data (firmware lcov).upload absolute coverage to Code Search.writing cleaned coverage file'
      ),
      api.post_check(
          post_process.StepCommandContains,
          'upload artifacts.upload code coverage data (firmware lcov).upload absolute coverage to Code Search.writing cleaned coverage file',
          ['--to_absolute_path', 'True'],
      ),
      api.post_check(
          post_process.MustRun,
          'upload artifacts.upload code coverage data (firmware lcov).Set merger properties'
      ), api.post_check(check_postsubmit_merger_props),
      api.post_check(
          post_process.DoesNotRun,
          'upload artifacts.upload code coverage data (firmware lcov).upload incremental coverage to gerrit'
      ), api.post_process(post_process.DropExpectation), cq=False,
      builder='fw-ec-postsubmit')
