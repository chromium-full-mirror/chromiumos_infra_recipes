# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Recipe that resolves tracked ChromeOS firmware regressions in Spanner."""

from typing import Generator

from PB.recipes.chromeos.firmware_bugs_analyzer import (
    FirmwareBugsAnalyzerProperties,)
from recipe_engine import config_types
from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeApi
from recipe_engine.recipe_test_api import RecipeTestApi
from recipe_engine.recipe_test_api import TestData

DEPS = [
    'recipe_engine/cipd',
    'recipe_engine/context',
    'recipe_engine/path',
    'recipe_engine/properties',
    'recipe_engine/step',
]

PROPERTIES = FirmwareBugsAnalyzerProperties

_CIPD_PACKAGE = 'chromiumos/infra/fw-bugs/${platform}'
_RELEASE_VERSION_TAG_PREFIX = 'fw_provisioning_release_version:'
# Cap analysis at 25m inside the 30m builder timeout so step cleanup finishes
# cleanly before LUCI aborts the task.
_ANALYZE_TIMEOUT_SECONDS = 25 * 60
# Cap prod-to-staging regression mirroring at 3m so sync + 25m analyze stays
# within the 30m builder timeout with headroom for CIPD/teardown.
_SYNC_TIMEOUT_SECONDS = 3 * 60


def _resolve_and_install_fw_bugs(api: RecipeApi,
                                 cipd_ref: str) -> config_types.Path:
  """Resolves the fw-bugs CIPD pin, emits output properties, and installs it.

  Args:
    api: Recipe engine API handle.
    cipd_ref: CIPD ref, version tag, or instance ID to resolve and install.

  Returns:
    Path to the installed fw-bugs executable.
  """
  install_directory = api.path.start_dir / 'cipd' / 'fw-bugs'
  with api.context(infra_steps=True):
    with api.step.nest('resolve fw-bugs package') as presentation:
      package_description = api.cipd.describe(
          package_name=_CIPD_PACKAGE,
          version=cipd_ref,
      )
      resolved_instance_id = package_description.pin.instance_id
      presentation.properties['fw_bugs_instance_id'] = resolved_instance_id
      release_version_tags = [
          tag_entry.tag
          for tag_entry in package_description.tags
          if tag_entry.tag.startswith(_RELEASE_VERSION_TAG_PREFIX)
      ]
      if release_version_tags:
        presentation.properties['fw_bugs_release_version'] = max(
            release_version_tags)

    ensure_file = api.cipd.EnsureFile()
    ensure_file.add_package(_CIPD_PACKAGE, resolved_instance_id)
    api.cipd.ensure(install_directory, ensure_file)
  return install_directory / 'fw-bugs'


def RunSteps(api: RecipeApi,
             properties: FirmwareBugsAnalyzerProperties) -> None:
  """Installs fw-bugs from CIPD and resolves pending firmware regressions.

  Args:
    api: Recipe engine API handle.
    properties: Input properties configuring CIPD version, target database,
      and pin scanning.

  Raises:
    StepFailure: If sync_from_database is set without staging=True.
  """
  if properties.sync_from_database and not properties.staging:
    raise api.step.StepFailure(
        'sync_from_database is only supported when staging is true')

  cipd_ref = properties.cipd_ref or 'latest'
  fw_bugs_binary = _resolve_and_install_fw_bugs(api, cipd_ref)

  if properties.sync_from_database:
    sync_command = [
        fw_bugs_binary,
        'sync',
        '-staging',
        '-from-database',
        properties.sync_from_database,
    ]
    api.step(
        'sync regressions from source database',
        sync_command,
        timeout=_SYNC_TIMEOUT_SECONDS,
    )

  analyze_command = [fw_bugs_binary, 'analyze']
  if properties.staging:
    analyze_command.append('-staging')
  if properties.builds_database:
    analyze_command.extend(['-builds-database', properties.builds_database])
  if properties.regression_id > 0:
    analyze_command.extend(['-id', str(properties.regression_id)])
  if properties.force:
    analyze_command.append('-force')
  if properties.skip_pin_scan:
    analyze_command.append('-skip-pin-scan')
  elif properties.dry_run_pins:
    analyze_command.append('-dry-run-pins')

  api.step(
      'analyze firmware regressions',
      analyze_command,
      timeout=_ANALYZE_TIMEOUT_SECONDS,
  )


def GenTests(api: RecipeTestApi) -> Generator[TestData, None, None]:
  """Generates recipe simulation test cases for firmware_bugs_analyzer.

  Args:
    api: Recipe test API handle.

  Yields:
    TestData instances covering production, pin-scan control flags, staging
    sync/split-DB, and guard error paths.
  """
  yield api.test(
      'prod_default',
      api.properties(FirmwareBugsAnalyzerProperties()),
      api.step_data(
          f'resolve fw-bugs package.cipd describe {_CIPD_PACKAGE}',
          api.cipd.example_describe(
              package_name=_CIPD_PACKAGE,
              version='latest',
              test_data_tags=[
                  'fw_provisioning_release_version:ctp_2026-12-08T00:00:00',
                  'fw_provisioning_release_version:ctp_2026-12-09T00:00:39',
              ],
          ),
      ),
      api.post_check(
          post_process.PropertyEquals,
          'fw_bugs_release_version',
          'fw_provisioning_release_version:ctp_2026-12-09T00:00:39',
      ),
      api.post_check(
          post_process.PropertyMatchesRE,
          'fw_bugs_instance_id',
          r'.+',
      ),
      api.post_check(
          post_process.DoesNotRun,
          'sync regressions from source database',
      ),
      api.post_check(
          post_process.StepCommandEquals,
          'analyze firmware regressions',
          ['[START_DIR]/cipd/fw-bugs/fw-bugs', 'analyze'],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'prod_dry_run_pins',
      api.properties(
          FirmwareBugsAnalyzerProperties(
              cipd_ref='prod',
              dry_run_pins=True,
          )),
      api.post_check(
          post_process.StepCommandEquals,
          'analyze firmware regressions',
          [
              '[START_DIR]/cipd/fw-bugs/fw-bugs',
              'analyze',
              '-dry-run-pins',
          ],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'prod_skip_pin_scan',
      api.properties(
          FirmwareBugsAnalyzerProperties(
              cipd_ref='prod',
              skip_pin_scan=True,
          )),
      api.post_check(
          post_process.StepCommandEquals,
          'analyze firmware regressions',
          [
              '[START_DIR]/cipd/fw-bugs/fw-bugs',
              'analyze',
              '-skip-pin-scan',
          ],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'staging_sync_and_split_builds',
      api.properties(
          FirmwareBugsAnalyzerProperties(
              cipd_ref='staging',
              staging=True,
              builds_database='build_metadata',
              sync_from_database='build_metadata',
              regression_id=42,
              force=True,
          )),
      api.post_check(
          post_process.StepCommandEquals,
          'sync regressions from source database',
          [
              '[START_DIR]/cipd/fw-bugs/fw-bugs',
              'sync',
              '-staging',
              '-from-database',
              'build_metadata',
          ],
      ),
      api.post_check(
          post_process.StepCommandEquals,
          'analyze firmware regressions',
          [
              '[START_DIR]/cipd/fw-bugs/fw-bugs',
              'analyze',
              '-staging',
              '-builds-database',
              'build_metadata',
              '-id',
              '42',
              '-force',
          ],
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'prod_sync_from_database_rejected',
      api.properties(
          FirmwareBugsAnalyzerProperties(
              staging=False,
              sync_from_database='build_metadata',
          )),
      api.post_check(
          post_process.DoesNotRun,
          'sync regressions from source database',
      ),
      api.post_check(
          post_process.DoesNotRun,
          'analyze firmware regressions',
      ),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )
