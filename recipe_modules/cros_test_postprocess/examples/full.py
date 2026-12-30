# Copyright 2019 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Exercises `cros_test_postprocess.downloaded_test_result` with a GS path.

Calls `downloaded_test_result` using a sample Cloud Storage URI and a
temporary local destination directory.
"""

DEPS = [
    'cros_test_postprocess',
    'recipe_engine/path',
]



def RunSteps(api):
  api.cros_test_postprocess.downloaded_test_result(
      gs_path='gs://a/b', local_path=api.path.mkdtemp())


def GenTests(api):
  yield api.test('basic')
