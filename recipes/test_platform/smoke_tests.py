# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Generic recipe that runs CIPD-packaged smoke tests for testplatform."""

import re
from typing import Any, Dict, Generator, List, Tuple

from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2
from PB.recipe_engine.result import RawResult
from PB.recipes.chromeos.test_platform.smoke_tests import (
    SmokeTestCheck,
    SmokeTestsProperties,
)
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
    'recipe_engine/raw_io',
    'recipe_engine/service_account',
    'recipe_engine/step',
]

PROPERTIES = SmokeTestsProperties

_DEFAULT_CIPD_VERSION = 'latest'
_DEFAULT_ID_TOKEN_FILE_FLAG = '-token-file'
_DEFAULT_TIMEOUT_SEC = 300
# recipe_engine/service_account.get_id_token invokes `luci-auth token -lifetime
# 3m`, so a pre-minted token is only guaranteed valid for 180 seconds.
_MAX_ID_TOKEN_TIMEOUT_SEC = 180
_CHECK_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._-]{0,127}$')
_RECORDED_TAG_PREFIXES = ('git_revision:', 'ctp_release_version:')

# Cached CIPD install metadata: (install_dir, instance_id, recorded_tags).
_InstalledPackage = Tuple[config_types.Path, str, List[str]]


def _split_relative_binary(binary: str) -> List[str]:
  """Validates that binary is a clean relative POSIX path and splits it."""
  if not binary or binary.startswith('/') or '\\' in binary:
    raise ValueError(f'binary {binary!r} must be a relative POSIX path')
  parts = [part for part in binary.split('/') if part]
  if not parts or any(part in ('.', '..') for part in parts):
    raise ValueError(
        f'binary {binary!r} must not contain "." or ".." path segments')
  return parts


def _validate_checks(
    checks: List[SmokeTestCheck],
) -> List[Tuple[SmokeTestCheck, List[str]]]:
  """Validates configured smoke checks before executing any steps.

  Args:
    checks: Configured SmokeTestCheck protos.

  Returns:
    List of (check, relative_binary_parts) tuples.

  Raises:
    ValueError: If the check list is empty or any check is misconfigured.
  """
  if not checks:
    raise ValueError('at least one smoke test check must be configured')

  seen_names = set()
  validated = []
  for idx, check in enumerate(checks):
    label = f'checks[{idx}]'
    if (not check.name or check.name != check.name.strip() or
        not _CHECK_NAME_RE.fullmatch(check.name)):
      raise ValueError(
          f'{label}: name {check.name!r} must match {_CHECK_NAME_RE.pattern} '
          'with no trailing whitespace')
    if check.name in seen_names:
      raise ValueError(f'{label}: duplicate check name {check.name!r}')
    seen_names.add(check.name)

    if not check.cipd_package or not check.cipd_package.strip():
      raise ValueError(f'{label} ({check.name}): cipd_package is required')
    binary_parts = _split_relative_binary(check.binary)

    if check.timeout_sec < 0:
      raise ValueError(f'{label} ({check.name}): timeout_sec must be >= 0')

    if check.id_token_file_flag and not check.id_token_audience:
      raise ValueError(f'{label} ({check.name}): id_token_file_flag requires '
                       'id_token_audience')
    if check.id_token_audience:
      if (not check.id_token_audience.startswith('https://') or
          any(ch.isspace() for ch in check.id_token_audience)):
        raise ValueError(
            f'{label} ({check.name}): id_token_audience must be an https:// '
            'URL without whitespace')
      if check.timeout_sec > _MAX_ID_TOKEN_TIMEOUT_SEC:
        raise ValueError(
            f'{label} ({check.name}): timeout_sec ({check.timeout_sec}) '
            f'exceeds the {_MAX_ID_TOKEN_TIMEOUT_SEC}s minimum ID token '
            'lifetime guaranteed by service_account.get_id_token; lower '
            'timeout_sec or mint refreshing tokens from LUCI_CONTEXT inside '
            'the binary')
      token_flag = check.id_token_file_flag or _DEFAULT_ID_TOKEN_FILE_FLAG
      if (not token_flag.startswith('-') or
          any(ch.isspace() for ch in token_flag)):
        raise ValueError(
            f'{label} ({check.name}): id_token_file_flag {token_flag!r} must '
            'start with "-" and contain no whitespace')

    validated.append((check, binary_parts))
  return validated


def _ensure_cipd_package(
    api: RecipeApi,
    package: str,
    version: str,
    cache: Dict[Tuple[str, str], _InstalledPackage],
) -> _InstalledPackage:
  """Resolves and installs a CIPD package once per (package, version)."""
  key = (package, version)
  if key in cache:
    return cache[key]

  install_dir = api.path.start_dir / 'cipd' / f'pkg_{len(cache)}'
  with api.context(infra_steps=True):
    description = api.cipd.describe(package_name=package, version=version)
    instance_id = description.pin.instance_id
    recorded_tags = sorted(
        entry.tag
        for entry in description.tags
        if entry.tag.startswith(_RECORDED_TAG_PREFIXES))
    ensure_file = api.cipd.EnsureFile()
    ensure_file.add_package(package, instance_id)
    api.cipd.ensure(install_dir, ensure_file)

  installed = (install_dir, instance_id, recorded_tags)
  cache[key] = installed
  return installed


def RunSteps(api: RecipeApi, properties: SmokeTestsProperties) -> RawResult:
  """Installs and executes each configured smoke test check.

  All checks are executed even when an earlier check fails, so a single broken
  service does not mask other failures.

  Args:
    api: Recipe engine API handle.
    properties: Input properties listing smoke test checks to run.

  Returns:
    RawResult with aggregated status and markdown summary.
  """
  try:
    validated_checks = _validate_checks(list(properties.checks))
  except ValueError as err:
    return RawResult(
        status=common_pb2.FAILURE,
        summary_markdown=f'Invalid smoke_tests properties: {err}',
    )

  cipd_cache: Dict[Tuple[str, str], _InstalledPackage] = {}
  installed_props: Dict[str, Dict[str, Any]] = {}
  summary_lines: List[str] = []
  passed = 0
  failed = 0
  infra_failed = 0
  warned = 0

  for check, binary_parts in validated_checks:
    version = check.cipd_version or _DEFAULT_CIPD_VERSION
    default_timeout = (
        _MAX_ID_TOKEN_TIMEOUT_SEC
        if check.id_token_audience else _DEFAULT_TIMEOUT_SEC)
    timeout_sec = check.timeout_sec or default_timeout
    with api.step.nest(check.name) as check_step:
      try:
        install_dir, instance_id, recorded_tags = _ensure_cipd_package(
            api, check.cipd_package, version, cipd_cache)
        installed_props[check.name] = {
            'package': check.cipd_package,
            'version': version,
            'instance_id': instance_id,
            'tags': recorded_tags,
        }
        check_step.properties['installed_cipd_packages'] = dict(installed_props)

        binary_path = install_dir
        for part in binary_parts:
          binary_path = binary_path / part

        cmd: List[object] = [binary_path, *check.args]
        if check.id_token_audience:
          id_token = api.service_account.default().get_id_token(
              check.id_token_audience)
          if not id_token:
            raise api.step.InfraFailure(
                f'luci-auth returned an empty ID token for '
                f'{check.id_token_audience}')
          token_flag = check.id_token_file_flag or _DEFAULT_ID_TOKEN_FILE_FLAG
          # raw_io.input_text writes to a mode-0600 temp file (removed after the
          # step exits) without logging its contents or exposing it on argv.
          cmd.extend(
              [token_flag,
               api.raw_io.input_text(id_token, name='id_token')])

        api.step(f'run {check.name}', cmd, timeout=timeout_sec)
        passed += 1
        summary_lines.append(f'- **PASS** `{check.name}`')
      except api.step.InfraFailure:
        if check.allow_failure:
          check_step.status = api.step.WARNING
          warned += 1
          summary_lines.append(
              f'- **WARN (infra, allow_failure)** `{check.name}`')
        else:
          check_step.status = api.step.EXCEPTION
          infra_failed += 1
          summary_lines.append(f'- **INFRA_FAILURE** `{check.name}`')
      except api.step.StepFailure as exc:
        if check.allow_failure:
          check_step.status = api.step.WARNING
          warned += 1
          detail = (f'timeout {timeout_sec}s, allow_failure'
                    if exc.had_timeout else 'allow_failure')
          summary_lines.append(f'- **WARN ({detail})** `{check.name}`')
        else:
          check_step.status = api.step.FAILURE
          failed += 1
          if exc.had_timeout:
            summary_lines.append(
                f'- **TIMEOUT ({timeout_sec}s)** `{check.name}`')
          else:
            summary_lines.append(f'- **FAIL** `{check.name}`')

  header = (f'Smoke tests: {passed} passed, {failed} failed, '
            f'{infra_failed} infra failed, {warned} warnings')
  summary_markdown = '\n'.join([header, '', *summary_lines])

  if failed > 0:
    status = common_pb2.FAILURE
  elif infra_failed > 0:
    status = common_pb2.INFRA_FAILURE
  else:
    status = common_pb2.SUCCESS
  return RawResult(status=status, summary_markdown=summary_markdown)


def GenTests(api: RecipeTestApi) -> Generator[TestData, None, None]:
  """Generates recipe simulation tests for test_platform/smoke_tests."""
  example_pkg = 'chromiumos/infra/example-smoketest/${platform}'
  example_url = 'https://example-service.a.run.app'
  latest_id = api.cipd.make_resolved_version('latest')
  staging_id = api.cipd.make_resolved_version('staging')

  yield api.test(
      'basic_with_id_token_pinning_and_cipd_cache',
      api.properties(
          SmokeTestsProperties(checks=[
              SmokeTestCheck(
                  name='service-a',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
                  args=[f'-url={example_url}', '-pool=pool1'],
                  id_token_audience=example_url,
              ),
              SmokeTestCheck(
                  name='service-a-subcmd',
                  cipd_package=example_pkg,
                  cipd_version='latest',
                  binary='bin/example-smoketest',
                  args=['replay', f'-url={example_url}'],
                  id_token_audience=example_url,
                  id_token_file_flag='--id-token-file',
                  timeout_sec=120,
              ),
              SmokeTestCheck(
                  name='service-a-staging',
                  cipd_package=example_pkg,
                  cipd_version='staging',
                  binary='example-smoketest',
              ),
          ])),
      api.step_data(
          f'service-a.cipd describe {example_pkg}',
          api.cipd.example_describe(
              package_name=example_pkg,
              version='latest',
              test_data_tags=[
                  'git_repository:https://example.invalid/repo',
                  'git_revision:deadbeef1234',
              ],
          ),
      ),
      api.step_data(
          f'service-a-staging.cipd describe {example_pkg}',
          api.cipd.example_describe(
              package_name=example_pkg,
              version='staging',
              test_data_tags=[
                  'ctp_release_version:ctp_2026-12-14T00:00:00',
                  'git_revision:cafebabe5678',
              ],
          ),
      ),
      # Verify ensure_installed pins to the exact instance ID returned by
      # cipd describe (not the floating ref).
      api.post_check(
          post_process.StepCommandContains,
          'service-a.ensure_installed',
          ['-ensure-file', f'{example_pkg} {latest_id}'],
      ),
      api.post_check(
          post_process.StepCommandContains,
          'service-a.get ID token for default account',
          ['luci-auth', 'token', '-use-id-token', '-audience', example_url],
      ),
      api.post_check(
          post_process.StepCommandEquals,
          'service-a.run service-a',
          [
              '[START_DIR]/cipd/pkg_0/example-smoketest',
              f'-url={example_url}',
              '-pool=pool1',
              '-token-file',
              'extra.secret.token.should.not.be.logged',
          ],
      ),
      # Verify default timeout is capped at 180s when id_token_audience is set.
      api.post_check(lambda check, steps: check(steps['service-a.run service-a']
                                                .timeout == 180)),
      # Second check shares (package, 'latest'): reuses pkg_0 and appends its
      # custom token flag after the subcommand and args.
      api.post_check(
          post_process.DoesNotRun,
          f'service-a-subcmd.cipd describe {example_pkg}',
      ),
      api.post_check(
          post_process.StepCommandEquals,
          'service-a-subcmd.run service-a-subcmd',
          [
              '[START_DIR]/cipd/pkg_0/bin/example-smoketest',
              'replay',
              f'-url={example_url}',
              '--id-token-file',
              'extra.secret.token.should.not.be.logged',
          ],
      ),
      # Third check requests a different cipd_version of the same package:
      # resolves and installs separately into pkg_1 with 300s default timeout.
      api.post_check(
          post_process.StepCommandContains,
          'service-a-staging.ensure_installed',
          ['-ensure-file', f'{example_pkg} {staging_id}'],
      ),
      api.post_check(
          post_process.StepCommandEquals,
          'service-a-staging.run service-a-staging',
          ['[START_DIR]/cipd/pkg_1/example-smoketest'],
      ),
      api.post_check(lambda check, steps: check(steps[
          'service-a-staging.run service-a-staging'].timeout == 300)),
      api.post_check(
          post_process.PropertyEquals,
          'installed_cipd_packages',
          {
              'service-a': {
                  'package': example_pkg,
                  'version': 'latest',
                  'instance_id': latest_id,
                  'tags': ['git_revision:deadbeef1234'],
              },
              'service-a-subcmd': {
                  'package': example_pkg,
                  'version': 'latest',
                  'instance_id': latest_id,
                  'tags': ['git_revision:deadbeef1234'],
              },
              'service-a-staging': {
                  'package':
                      example_pkg,
                  'version':
                      'staging',
                  'instance_id':
                      staging_id,
                  'tags': [
                      'ctp_release_version:ctp_2026-12-14T00:00:00',
                      'git_revision:cafebabe5678',
                  ],
              },
          },
      ),
      api.post_check(
          post_process.SummaryMarkdown,
          'Smoke tests: 3 passed, 0 failed, 0 infra failed, 0 warnings\n\n'
          '- **PASS** `service-a`\n'
          '- **PASS** `service-a-subcmd`\n'
          '- **PASS** `service-a-staging`',
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'continues_after_failure_and_timeout',
      api.properties(
          SmokeTestsProperties(checks=[
              SmokeTestCheck(
                  name='failing-check',
                  cipd_package=example_pkg,
                  cipd_version='staging',
                  binary='example-smoketest',
              ),
              SmokeTestCheck(
                  name='slow-check',
                  cipd_package=example_pkg,
                  cipd_version='staging',
                  binary='example-smoketest',
                  timeout_sec=120,
              ),
              SmokeTestCheck(
                  name='passing-check',
                  cipd_package='chromiumos/infra/other-smoketest/${platform}',
                  binary='other-smoketest',
                  timeout_sec=600,
              ),
          ])),
      api.step_data('failing-check.run failing-check', retcode=1),
      api.step_data('slow-check.run slow-check', times_out_after=121),
      api.post_check(post_process.MustRun, 'passing-check.run passing-check'),
      api.post_check(
          post_process.SummaryMarkdown,
          'Smoke tests: 1 passed, 2 failed, 0 infra failed, 0 warnings\n\n'
          '- **FAIL** `failing-check`\n'
          '- **TIMEOUT (120s)** `slow-check`\n'
          '- **PASS** `passing-check`',
      ),
      api.post_process(post_process.DropExpectation),
      status='FAILURE',
  )

  yield api.test(
      'cipd_describe_infra_failure_continues_remaining_checks',
      api.properties(
          SmokeTestsProperties(checks=[
              SmokeTestCheck(
                  name='broken-cipd',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
              ),
              SmokeTestCheck(
                  name='healthy-check',
                  cipd_package='chromiumos/infra/other-smoketest/${platform}',
                  binary='other-smoketest',
              ),
          ])),
      api.step_data(f'broken-cipd.cipd describe {example_pkg}', retcode=1),
      api.post_check(post_process.StepException, 'broken-cipd'),
      api.post_check(post_process.DoesNotRun, 'broken-cipd.run broken-cipd'),
      api.post_check(post_process.MustRun, 'healthy-check.run healthy-check'),
      api.post_check(
          post_process.SummaryMarkdown,
          'Smoke tests: 1 passed, 0 failed, 1 infra failed, 0 warnings\n\n'
          '- **INFRA_FAILURE** `broken-cipd`\n'
          '- **PASS** `healthy-check`',
      ),
      api.post_process(post_process.DropExpectation),
      status='INFRA_FAILURE',
  )

  yield api.test(
      'allow_failure_warns_without_failing_build',
      api.properties(
          SmokeTestsProperties(checks=[
              SmokeTestCheck(
                  name='soft-test-fail',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
                  allow_failure=True,
              ),
              SmokeTestCheck(
                  name='soft-timeout',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
                  timeout_sec=60,
                  allow_failure=True,
              ),
              SmokeTestCheck(
                  name='soft-infra-fail',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
                  id_token_audience=example_url,
                  allow_failure=True,
              ),
          ])),
      api.step_data('soft-test-fail.run soft-test-fail', retcode=1),
      api.step_data('soft-timeout.run soft-timeout', times_out_after=61),
      api.step_data(
          'soft-infra-fail.get ID token for default account',
          retcode=1,
      ),
      api.post_check(post_process.StepWarning, 'soft-test-fail'),
      api.post_check(post_process.StepWarning, 'soft-timeout'),
      api.post_check(post_process.StepWarning, 'soft-infra-fail'),
      api.post_check(
          post_process.SummaryMarkdown,
          'Smoke tests: 0 passed, 0 failed, 0 infra failed, 3 warnings\n\n'
          '- **WARN (allow_failure)** `soft-test-fail`\n'
          '- **WARN (timeout 60s, allow_failure)** `soft-timeout`\n'
          '- **WARN (infra, allow_failure)** `soft-infra-fail`',
      ),
      api.post_process(post_process.StatusSuccess),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty_id_token_is_infra_failure',
      api.properties(
          SmokeTestsProperties(checks=[
              SmokeTestCheck(
                  name='auth-empty',
                  cipd_package=example_pkg,
                  binary='example-smoketest',
                  id_token_audience=example_url,
              ),
          ])),
      api.step_data(
          'auth-empty.get ID token for default account',
          api.raw_io.stream_output_text('   \n', stream='stdout'),
      ),
      api.post_check(post_process.DoesNotRun, 'auth-empty.run auth-empty'),
      api.post_process(post_process.DropExpectation),
      status='INFRA_FAILURE',
  )

  invalid_cases = [
      ('empty_checks', SmokeTestsProperties()),
      (
          'missing_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(cipd_package=example_pkg, binary='tool'),
          ]),
      ),
      (
          'pipe_in_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='a|b', cipd_package=example_pkg, binary='t'),
          ]),
      ),
      (
          'newline_in_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='bad\nname', cipd_package=example_pkg,
                             binary='t'),
          ]),
      ),
      (
          'backtick_in_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='bad`name', cipd_package=example_pkg,
                             binary='t'),
          ]),
      ),
      (
          'trailing_space_in_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='bad ', cipd_package=example_pkg, binary='t'),
          ]),
      ),
      (
          'overlong_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='a' *
                             129, cipd_package=example_pkg, binary='t'),
          ]),
      ),
      (
          'duplicate_name',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='dup', cipd_package=example_pkg, binary='a'),
              SmokeTestCheck(name='dup', cipd_package=example_pkg, binary='b'),
          ]),
      ),
      (
          'missing_cipd_package',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='no-pkg', binary='tool'),
          ]),
      ),
      (
          'absolute_binary',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='abs', cipd_package=example_pkg,
                             binary='/usr/bin/tool'),
          ]),
      ),
      (
          'traversal_binary',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='trav', cipd_package=example_pkg,
                             binary='../tool'),
          ]),
      ),
      (
          'negative_timeout',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='neg', cipd_package=example_pkg,
                             binary='tool', timeout_sec=-5),
          ]),
      ),
      (
          'timeout_exceeds_id_token_lifetime',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='long-auth', cipd_package=example_pkg,
                             binary='tool', id_token_audience=example_url,
                             timeout_sec=181),
          ]),
      ),
      (
          'token_flag_without_audience',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='flag-only', cipd_package=example_pkg,
                             binary='tool', id_token_file_flag='-token-file'),
          ]),
      ),
      (
          'non_https_audience',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='http-aud', cipd_package=example_pkg,
                             binary='tool',
                             id_token_audience='http://example.com'),
          ]),
      ),
      (
          'invalid_token_flag',
          SmokeTestsProperties(checks=[
              SmokeTestCheck(name='bad-flag', cipd_package=example_pkg,
                             binary='tool', id_token_audience=example_url,
                             id_token_file_flag='token-file'),
          ]),
      ),
  ]
  for case_name, props in invalid_cases:
    yield api.test(
        f'invalid_{case_name}',
        api.properties(props),
        api.post_check(
            post_process.SummaryMarkdownRE,
            r'^Invalid smoke_tests properties:',
        ),
        api.post_process(post_process.DropExpectation),
        status='FAILURE',
    )
