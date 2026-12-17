# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for CrosSdkApi bucket properties."""

from typing import Generator

from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeApi
from recipe_engine.recipe_test_api import RecipeTestApi
from recipe_engine.recipe_test_api import TestData

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/buildbucket',
    'cros_sdk',
]


def RunSteps(api: RecipeApi) -> None:
  """Verify SDK and prebuilts bucket properties for prod and staging."""
  is_staging = api.buildbucket.build.builder.bucket == 'staging'
  api.assertions.assertEqual(
      api.cros_sdk.sdk_bucket,
      'staging-chromiumos-sdk' if is_staging else 'chromiumos-sdk',
  )
  api.assertions.assertEqual(
      api.cros_sdk.prebuilts_bucket,
      'staging-chromeos-prebuilt' if is_staging else 'chromeos-prebuilt',
  )


def GenTests(api: RecipeTestApi) -> Generator[TestData, None, None]:
  """Generate prod and staging bucket test cases."""
  yield api.test(
      'prod',
      api.buildbucket.generic_build(bucket='pupr'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'staging',
      api.buildbucket.generic_build(bucket='staging'),
      api.post_process(post_process.DropExpectation),
  )
