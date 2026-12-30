# Copyright 2023 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Smoke-tests `skylab_results` test API helper constructors.

Invokes `hw_test()`, `skylab_task()`, and `skylab_result()` on
`api.skylab_results.test_api` to ensure they construct cleanly.
"""

DEPS = [
    'recipe_engine/assertions',
    'skylab_results',
]



def RunSteps(api):
  api.skylab_results.test_api.hw_test()
  api.skylab_results.test_api.skylab_task()
  api.skylab_results.test_api.skylab_result()


def GenTests(api):
  yield api.test('basic')
