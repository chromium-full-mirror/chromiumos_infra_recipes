# Copyright 2020 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

# pylint: disable=missing-module-docstring
# TODO(b/303696694): Add a simple docstring here.

from PB.recipe_modules.chromeos.tast_results.tast_results import TastResultsProperties

DEPS = [
    'recipe_engine/buildbucket',
    'recipe_engine/path',
    'recipe_engine/properties',
    'tast_results',
]



def RunSteps(api):
  temp_dir = api.path.mkdtemp(prefix='test-results')
  api.tast_results.archive_dir(temp_dir, '1')


def GenTests(api):
  yield api.test(
      'basic',
      api.properties(
          **{
              '$chromeos/tast_results':
                  TastResultsProperties(archive_gs_bucket='archive-bucket')
          }))

  yield api.test(
      'default_prod',
      api.buildbucket.generic_build(bucket='postsubmit'),
  )

  yield api.test(
      'default_staging',
      api.buildbucket.generic_build(bucket='staging'),
  )
