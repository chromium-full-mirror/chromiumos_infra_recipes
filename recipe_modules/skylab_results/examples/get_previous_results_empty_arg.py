# Copyright 2023 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Exercises `skylab_results.get_previous_results` with empty inputs.

Verifies that passing empty build ID and unit lists returns an empty
response list.
"""

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/buildbucket',
    'skylab_results',
]



def RunSteps(api):
  responses = api.skylab_results.get_previous_results([], [])
  api.assertions.assertEqual(len(responses), 0)


def GenTests(api):
  yield api.test('basic')
