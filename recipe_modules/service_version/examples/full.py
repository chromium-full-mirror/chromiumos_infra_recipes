# Copyright 2021 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

# pylint: disable=missing-module-docstring
# TODO(b/303696694): Add a simple docstring here.

from recipe_engine import post_process

from PB.recipe_modules.chromeos.service_version.service_version import ServiceVersionProperties
from PB.test_platform import service_version

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/properties',
    'service_version',
]



def RunSteps(api):
  api.service_version.validate_service_version_if_exists()


def GenTests(api):
  yield api.test('no-service-version-no-validation-performed',)

  yield api.test(
      'empty-service-version-no-validation-performed',
      api.properties(
          **{
              '$chromeos/service_version':
                  ServiceVersionProperties(
                      version=service_version.ServiceVersion())
          }))

  yield api.test(
      'good-crosfleet-version-bad-skylab-version',
      api.properties(
          **{
              '$chromeos/service_version':
                  ServiceVersionProperties(
                      version=service_version.ServiceVersion(
                          crosfleet_tool=4, skylab_tool=3))
          }),
      api.post_check(post_process.StepSuccess,
                     'validate crosfleet tool version'),
      api.post_check(post_process.StepFailure, 'validate skylab tool version'),
      api.post_check(post_process.SummaryMarkdownRE,
                     r'outdated version of the skylab tool'),
      status='FAILURE',
  )

  yield api.test(
      'bad-crosfleet-version-good-skylab-version',
      api.properties(
          **{
              '$chromeos/service_version':
                  ServiceVersionProperties(
                      version=service_version.ServiceVersion(
                          crosfleet_tool=3, skylab_tool=4))
          }),
      api.post_check(post_process.StepFailure,
                     'validate crosfleet tool version'),
      api.post_check(post_process.DoesNotRun, 'validate skylab tool version'),
      api.post_check(post_process.SummaryMarkdownRE,
                     r'outdated version of the crosfleet tool'),
      status='FAILURE',
  )

  yield api.test(
      'bad-crosfleet-version-bad-skylab-version',
      api.properties(
          **{
              '$chromeos/service_version':
                  ServiceVersionProperties(
                      version=service_version.ServiceVersion(
                          crosfleet_tool=3, skylab_tool=3))
          }),
      api.post_check(post_process.StepFailure,
                     'validate crosfleet tool version'),
      api.post_check(post_process.DoesNotRun, 'validate skylab tool version'),
      api.post_check(post_process.SummaryMarkdownRE,
                     r'outdated version of the crosfleet tool'),
      status='FAILURE',
  )

  yield api.test(
      'good-crosfleet-version-good-skylab-version',
      api.properties(
          **{
              '$chromeos/service_version':
                  ServiceVersionProperties(
                      version=service_version.ServiceVersion(
                          crosfleet_tool=4, skylab_tool=4))
          }))
