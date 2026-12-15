# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for api.gerrit.delete_branch_remote."""

from recipe_engine import post_process

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/properties',
    'recipe_engine/raw_io',
    'gerrit',
]

TEST_HOST = 'chromium-review.googlesource.com'
TEST_PROJECT = 'chromiumos/overlays/chromiumos-overlay'
TEST_BRANCH = 'stabilize-testbranch-15185.10.B'
EXPECTED_URL = ('https://chromium-review.googlesource.com/a/projects/'
                'chromiumos%2Foverlays%2Fchromiumos-overlay/branches/'
                'stabilize-testbranch-15185.10.B')


def RunSteps(api):
  ignore_not_found = api.properties.get('ignore_not_found', False)
  deleted = api.gerrit.delete_branch_remote(
      TEST_HOST,
      TEST_PROJECT,
      TEST_BRANCH,
      ignore_not_found=ignore_not_found,
  )
  expected_deleted = api.properties.get('expected_deleted', True)
  api.assertions.assertEqual(deleted, expected_deleted)


def GenTests(api):
  step_name = (f'delete branch {TEST_BRANCH} in {TEST_PROJECT}.'
               f'curl DELETE {EXPECTED_URL}')

  yield api.test(
      'deleted',
      api.post_check(
          post_process.StepCommandContains,
          step_name,
          ['curl', '-sS', '-X', 'DELETE'],
      ),
      api.post_check(post_process.StepCommandContains, step_name,
                     [EXPECTED_URL]),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'not-found-ignored',
      api.properties(ignore_not_found=True, expected_deleted=False),
      api.step_data(step_name, stdout=api.raw_io.output('Not found\n404')),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'not-found-fails',
      api.properties(ignore_not_found=False),
      api.step_data(step_name, stdout=api.raw_io.output('Not found\n404')),
      api.post_check(post_process.StepFailure,
                     f'delete branch {TEST_BRANCH} in {TEST_PROJECT}'),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'forbidden-no-retry',
      api.properties(ignore_not_found=True),
      api.step_data(step_name, stdout=api.raw_io.output('Forbidden\n403')),
      api.post_check(post_process.DoesNotRun, f'{step_name} (2)'),
      api.post_check(post_process.StepFailure,
                     f'delete branch {TEST_BRANCH} in {TEST_PROJECT}'),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'transient-500-retried',
      api.step_data(step_name, stdout=api.raw_io.output('Internal error\n500')),
      api.step_data(f'{step_name} (2)', stdout=api.raw_io.output('\n204')),
      api.post_check(post_process.MustRun, f'{step_name} (2)'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'invalid-output',
      api.step_data(step_name, stdout=api.raw_io.output('not-a-status')),
      api.post_check(post_process.StepFailure,
                     f'delete branch {TEST_BRANCH} in {TEST_PROJECT}'),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )
