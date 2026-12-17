# Copyright 2023 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Verify that uprev_sdk() creates local uprev commits as expected."""

from typing import Generator

from PB.recipe_modules.chromeos.pupr_local_uprev import (pupr_local_uprev as
                                                         pupr_local_uprev_pb2)
from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeApi
from recipe_engine.recipe_test_api import RecipeTestApi
from recipe_engine.recipe_test_api import TestData
from RECIPE_MODULES.chromeos.pupr_local_uprev import api as pupr_local_uprev_api

DEPS = [
    'recipe_engine/buildbucket',
    'recipe_engine/properties',
    'pupr_local_uprev',
]


def RunSteps(api: RecipeApi):
  """Main test case logic."""
  api.pupr_local_uprev.uprev_sdk('cros_sdk')


def GenTests(api: RecipeTestApi) -> Generator[TestData, None, None]:
  """Specific test cases on uprev_sdk()."""
  valid_version = '2023.03.14.159265'
  valid_template = '2023/03/%(target)s-2023.03.14.159265.tar.xz'

  def _spec_props(**kwargs) -> TestData:
    kwargs.setdefault('sdk_version', valid_version)
    kwargs.setdefault('toolchain_template', valid_template)
    return api.properties(
        **{
            '$chromeos/pupr_local_uprev':
                pupr_local_uprev_pb2.PuprLocalUprevProperties(
                    sdk_uprev_spec=pupr_local_uprev_pb2.SdkUprevSpec(**kwargs),
                ),
        })

  def _prod_build() -> TestData:
    return api.buildbucket.generic_build(
        bucket='pupr',
        builder='chromiumos-sdk-pupr-generator',
    )

  def _staging_build() -> TestData:
    return api.buildbucket.generic_build(
        bucket='staging',
        builder='staging-chromiumos-sdk-pupr-generator',
    )

  def _assert_request_buckets(
      binhost_bucket: str,
      sdk_bucket: str,
  ) -> TestData:
    return api.post_check(
        post_process.LogContains,
        'uprev sdk.call chromite.api.SdkService/Uprev',
        'request',
        [
            f'"binhostGsBucket": "{binhost_bucket}"',
            f'"sdkGsBucket": "{sdk_bucket}"',
        ],
    )

  def _invalid_spec_test(
      name: str,
      summary_regex: str,
      *extra_test_data: TestData,
      **spec_kwargs,
  ) -> TestData:
    return api.test(
        name,
        *extra_test_data,
        _spec_props(**spec_kwargs),
        api.post_check(
            post_process.StepException,
            'uprev sdk.validate SDK uprev spec',
        ),
        api.post_check(post_process.SummaryMarkdownRE, summary_regex),
        api.post_process(post_process.DropExpectation),
        status='INFRA_FAILURE',
    )

  yield api.test(
      'basic',
      _spec_props(),
      api.post_check(
          post_process.StepSuccess,
          'uprev sdk.validate SDK uprev spec',
      ),
      _assert_request_buckets(
          'gs://chromeos-prebuilt',
          'gs://chromiumos-sdk',
      ),
      api.post_check(post_process.StepSuccess, 'uprev sdk.commit uprev'),
      api.post_check(post_process.StepSuccess,
                     'uprev sdk.commit uprev.commit in overlays'),
      api.post_check(post_process.StepSuccess,
                     'uprev sdk.commit uprev.commit in chromiumos-overlay'),
      # Assertions about the commit message
      api.post_check(
          post_process.LogContains,
          'uprev sdk.commit uprev.commit in overlays.write commit message',
          'commit_msg_tmp_2', ['SDK: Automatic uprev to 2023.03.14.159265.']),
      api.post_check(
          post_process.LogDoesNotContain,
          'uprev sdk.commit uprev.commit in overlays.write commit message',
          'commit_msg_tmp_2', [pupr_local_uprev_api.UPREV_VERSION_LABEL]))

  yield api.test(
      'staging',
      _staging_build(),
      _spec_props(),
      _assert_request_buckets(
          'gs://staging-chromeos-prebuilt',
          'gs://staging-chromiumos-sdk',
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'deprecated-matching-buckets',
      _prod_build(),
      _spec_props(
          binhost_gs_bucket='gs://chromeos-prebuilt/',
          sdk_gs_bucket='chromiumos-sdk',
      ),
      _assert_request_buckets(
          'gs://chromeos-prebuilt',
          'gs://chromiumos-sdk',
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield _invalid_spec_test(
      'prod-rejects-mismatched-bucket',
      r'Disallowed sdk_gs_bucket',
      _prod_build(),
      sdk_gs_bucket='gs://staging-chromiumos-sdk',
  )

  yield _invalid_spec_test(
      'staging-rejects-prod-bucket',
      r'Disallowed binhost_gs_bucket',
      _staging_build(),
      binhost_gs_bucket='gs://chromeos-prebuilt',
  )

  yield _invalid_spec_test(
      'no-sdk-version',
      r'No SDK version specified\.',
      sdk_version='',
  )

  yield _invalid_spec_test(
      'invalid-sdk-version',
      r'Invalid sdk_version',
      sdk_version='2023.03.14;bad',
  )

  yield _invalid_spec_test(
      'no-toolchain-template',
      r'No toolchain template specified\.',
      toolchain_template='',
  )

  yield _invalid_spec_test(
      'invalid-toolchain-template-path-segment',
      r'Invalid toolchain_template',
      toolchain_template='2023/./%(target)s.tar.xz',
  )

  yield _invalid_spec_test(
      'invalid-toolchain-template-chars',
      r'Invalid toolchain_template',
      toolchain_template='2023/03/%(target)s;bad',
  )
