# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for CftContainerCacheApi.get_or_build()."""

import json

from google.protobuf import json_format

from PB.chromite.api.test import BuildTestServiceContainersResponse
from PB.chromite.api.test import TestServiceContainerBuildResult
from PB.chromiumos.build.api.container_metadata import ContainerImageInfo
from PB.chromiumos.build.api.container_metadata import GcrRepository
from PB.chromiumos.builder_config import BuilderConfig
from PB.go.chromium.org.luci.buildbucket.proto import (builds_service as
                                                       builds_service_pb2)
from PB.go.chromium.org.luci.buildbucket.proto import common as bb_common_pb2
from recipe_engine import post_process

DEPS = [
    'recipe_engine/assertions',
    'recipe_engine/buildbucket',
    'recipe_engine/properties',
    'recipe_engine/time',
    'cft_container_cache',
    'cros_version',
    'test_util',
]

_PARENT_ID = 8766842719767962417
_CURRENT_ID = 8945511751514863184
_SIBLING_ID = 8766842719767962418
_CQ_SA = 'chromeos-cq@chromeos-bot.iam.gserviceaccount.com'
_OTHER_SA = 'chromiumos-ci-prod@chromeos-bot.iam.gserviceaccount.com'

_CACHE_STEP = 'cached container info from buildbucket'
_SEARCH_STEP = f'{_CACHE_STEP}.search sibling cache builds'
_ADD_TAG_STEP = 'buildbucket.add_tags_to_current_build'
_STARTED_STEP = 'publish container cache status: started'
_COMPLETED_STEP = 'publish container cache status: completed'


def _get_step(attempt=1, build_id=_SIBLING_ID):
  return f'{_CACHE_STEP}.attempt-{attempt}.get sibling {build_id}'


def _sample_response(kind='success'):
  if kind == 'empty':
    return BuildTestServiceContainersResponse()
  if kind == 'unset':
    return BuildTestServiceContainersResponse(
        results=[TestServiceContainerBuildResult(name='cros-dut')])
  if kind == 'failure':
    result = TestServiceContainerBuildResult(
        name='cros-dut',
        failure=TestServiceContainerBuildResult.Failure(
            error_message='docker push failed'),
    )
  else:
    result = TestServiceContainerBuildResult(
        name='cros-dut',
        success=TestServiceContainerBuildResult.Success(
            image_info=ContainerImageInfo(
                name='cros-dut',
                digest='abcdef1234567890',
                repository=GcrRepository(
                    hostname='us-docker.pkg.dev',
                    project='cros-registry/test-services',
                ),
            )),
    )
  return BuildTestServiceContainersResponse(results=[result])


def _check_search_request(check, steps, expected_scope):
  req = json.loads(steps[_SEARCH_STEP].stdin)['requests'][0]['searchBuilds']
  pred = req['predicate']
  check(pred.get('childOf') == str(_PARENT_ID))
  check(pred['builder'] == {'project': 'chromeos'})
  check(pred['tags'] == [{
      'key': 'cft_container_cache',
      'value': expected_scope,
  }])
  fields = set(req['mask']['fields'].split(','))
  check(
      fields == {
          'builder',
          'id',
          'infra.backend.config',
          'infra.swarming.taskServiceAccount',
          'status',
          'tags',
      })


def _check_get_request(check, steps, step_name):
  req = json.loads(steps[step_name].stdin)['requests'][0]['getBuild']
  fields = set(req['fields'].split(','))
  check(
      fields == {
          'builder',
          'id',
          'infra.backend.config',
          'infra.swarming.taskServiceAccount',
          'output.properties',
          'status',
      })


def RunSteps(api):
  config = BuilderConfig(
      id=BuilderConfig.Id(type=BuilderConfig.Id.CQ),
      general=BuilderConfig.General(
          manifest=(BuilderConfig.General.PUBLIC if api.properties
                    .get('public', False) else BuilderConfig.General.PRIVATE)),
  )
  built = []
  expected = _sample_response(api.properties.get('response_kind', 'success'))

  def _build():
    built.append(True)
    return expected

  got = api.cft_container_cache.get_or_build(config, _build)
  api.assertions.assertEqual(got, expected)
  api.assertions.assertEqual(bool(built), api.properties.get('expect_build'))


def GenTests(api):
  completed_payload = {
      'status': 'completed',
      'response': json_format.MessageToDict(_sample_response()),
  }
  failed_payload = {
      'status': 'completed',
      'response': json_format.MessageToDict(_sample_response('failure')),
  }
  empty_payload = {
      'status': 'completed',
      'response': json_format.MessageToDict(_sample_response('empty')),
  }
  unset_payload = {
      'status': 'completed',
      'response': json_format.MessageToDict(_sample_response('unset')),
  }
  started_payload = {'status': 'started'}
  rpc_err = builds_service_pb2.BatchResponse(responses=[{
      'error': {
          'code': 14,
          'message': 'unavailable',
      },
  }])

  def _make_build(build_id=_CURRENT_ID, bucket='cq',
                  status=bb_common_pb2.SUCCESS, ancestor_ids=(_PARENT_ID,),
                  sa=_CQ_SA, tag_scope=None, output_cache=None, on_backend=True,
                  bad_backend_sa=False, infra_led_shadow=None):
    tags = ([
        bb_common_pb2.StringPair(key='cft_container_cache', value=tag_scope)
    ] if tag_scope is not None else [])
    out_props = ({
        'cft_container_cache': output_cache,
    } if output_cache is not None else None)
    msg = api.test_util.test_build(
        builder='atlas-cq',
        bucket=bucket,
        build_id=build_id,
        on_backend=on_backend,
        ancestor_ids=list(ancestor_ids),
        tags=tags,
        status=status,
        output_properties=out_props,
    ).message
    if infra_led_shadow:
      msg.infra.led.shadowed_bucket = infra_led_shadow
    if bad_backend_sa:
      msg.infra.swarming.task_service_account = ''
      msg.infra.backend.config['service_account'] = True
    elif sa is None:
      msg.infra.swarming.task_service_account = ''
      if 'service_account' in msg.infra.backend.config:
        del msg.infra.backend.config['service_account']
    else:
      api.buildbucket.update_backend_service_account(msg, sa)
    return msg

  def _current_build(**kwargs):
    return api.buildbucket.build(_make_build(**kwargs))

  def _sibling(**kwargs):
    kwargs.setdefault('build_id', _SIBLING_ID)
    kwargs.setdefault('bucket', 'all-partners')
    kwargs.setdefault('tag_scope', 'private')
    return _make_build(**kwargs)

  for name, public, on_backend, expected_scope in [
      ('bb-producer-public', True, True, 'public'),
      ('bb-producer-private-swarming-sa', False, False, 'private'),
  ]:
    yield api.test(
        name,
        _current_build(on_backend=on_backend),
        api.properties(expect_build=True, public=public),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.buildbucket.simulated_search_results([], step_name=_SEARCH_STEP),
        api.post_check(lambda check, steps, scope=expected_scope: check(steps[
            _ADD_TAG_STEP].output_properties.get(
                '$recipe_engine/buildbucket/runtime-tags', {}).get(
                    'cft_container_cache') == [scope])),
        api.post_check(post_process.MustRun, _STARTED_STEP),
        api.post_check(post_process.PropertyEquals, 'cft_container_cache',
                       completed_payload),
        api.post_process(post_process.DropExpectation),
    )

  for response_kind in ('failure', 'empty', 'unset'):
    yield api.test(
        f'bb-producer-{response_kind}-not-published',
        _current_build(),
        api.properties(expect_build=True, response_kind=response_kind),
        api.cros_version.workspace_version('R126-15870.0.0'),
        api.buildbucket.simulated_search_results([], step_name=_SEARCH_STEP),
        api.post_check(post_process.MustRun, _STARTED_STEP),
        api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
        api.post_process(post_process.DropExpectation),
    )

  for name, build_kwargs, extra_props, version in [
      ('bb-skip-empty-ancestors', {
          'ancestor_ids': [],
      }, {}, 'R126-15870.0.0'),
      ('bb-skip-led-shadow', {}, {
          '$recipe_engine/led': {
              'shadowed_bucket': 'cq',
          },
      }, 'R126-15870.0.0'),
      ('bb-skip-led-swarming', {}, {
          '$recipe_engine/led': {
              'led_run_id': 'led-123',
          },
      }, 'R126-15870.0.0'),
      ('bb-skip-infra-led-shadow', {
          'infra_led_shadow': 'cq',
      }, {}, 'R126-15870.0.0'),
      ('bb-skip-empty-sa', {
          'sa': None,
      }, {}, 'R126-15870.0.0'),
      ('bb-skip-non-string-sa', {
          'bad_backend_sa': True,
      }, {}, 'R126-15870.0.0'),
      ('unsupported-version-skips-cache', {}, {}, 'R126-15869.0.0'),
  ]:
    yield api.test(
        name,
        _current_build(**build_kwargs),
        api.properties(expect_build=True, **extra_props),
        api.cros_version.workspace_version(version),
        api.post_check(post_process.DoesNotRun, _SEARCH_STEP),
        api.post_check(post_process.DoesNotRun, _ADD_TAG_STEP),
        api.post_check(post_process.DoesNotRun, _STARTED_STEP),
        api.post_check(post_process.DoesNotRun, _COMPLETED_STEP),
        api.post_process(post_process.DropExpectation),
    )

  # Cross-bucket CQ hit with same SA; verifies Build-relative fields & ordering.
  yield api.test(
      'cross-bucket-hit-prefers-success',
      _current_build(bucket='cq'),
      api.properties(expect_build=False),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_search_results(
          [
              _sibling(build_id=_SIBLING_ID + 1, status=bb_common_pb2.STARTED,
                       output_cache=started_payload),
              _sibling(status=bb_common_pb2.SUCCESS,
                       output_cache=completed_payload),
          ],
          step_name=_SEARCH_STEP,
      ),
      api.buildbucket.simulated_get(
          _sibling(status=bb_common_pb2.SUCCESS,
                   output_cache=completed_payload),
          step_name=_get_step(),
      ),
      api.post_check(_check_search_request, 'private'),
      api.post_check(_check_get_request, _get_step()),
      api.post_check(post_process.DoesNotRun,
                     _get_step(build_id=_SIBLING_ID + 1)),
      api.post_check(post_process.DoesNotRun, _ADD_TAG_STEP),
      api.post_process(post_process.DropExpectation),
  )

  # Filters out self ID, wrong tag, wrong SA, and empty SA on search.
  yield api.test(
      'search-filters-unmatched-siblings',
      _current_build(),
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_search_results(
          [
              _sibling(build_id=_CURRENT_ID, output_cache=completed_payload),
              _sibling(build_id=_SIBLING_ID, tag_scope='public'),
              _sibling(build_id=_SIBLING_ID + 1, sa=_OTHER_SA),
              _sibling(build_id=_SIBLING_ID + 2, sa=None),
          ],
          step_name=_SEARCH_STEP,
      ),
      api.post_check(post_process.DoesNotRun, _get_step()),
      api.post_process(post_process.DropExpectation),
  )

  # Polls STARTED -> completed, surviving a transient get RPC error on attempt 1.
  yield api.test(
      'poll-retries-rpc-error-and-started',
      _current_build(),
      api.properties(expect_build=False),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_search_results(
          [
              _sibling(status=bb_common_pb2.STARTED,
                       output_cache=started_payload)
          ],
          step_name=_SEARCH_STEP,
      ),
      api.buildbucket.simulated_batch_search_output(
          rpc_err, step_name=_get_step(attempt=1)),
      api.buildbucket.simulated_get(
          _sibling(status=bb_common_pb2.STARTED, output_cache=started_payload),
          step_name=_get_step(attempt=2),
      ),
      api.buildbucket.simulated_get(
          _sibling(status=bb_common_pb2.STARTED,
                   output_cache=completed_payload),
          step_name=_get_step(attempt=3),
      ),
      api.post_process(post_process.DropExpectation),
  )

  # Immediate fallback (no attempt-2) when ended producers lack a valid payload.
  invalid_siblings = [
      (bb_common_pb2.FAILURE, _CQ_SA, failed_payload),
      (bb_common_pb2.CANCELED, _CQ_SA, started_payload),
      (bb_common_pb2.SUCCESS, _OTHER_SA, completed_payload),
      (bb_common_pb2.SUCCESS, _CQ_SA, 'not-a-dict'),
      (bb_common_pb2.SUCCESS, _CQ_SA, {
          'status': 'completed'
      }),
      (bb_common_pb2.SUCCESS, _CQ_SA, {
          'status': 'completed',
          'response': {
              'results': 'not-a-list',
          },
      }),
      (bb_common_pb2.SUCCESS, _CQ_SA, empty_payload),
      (bb_common_pb2.SUCCESS, _CQ_SA, unset_payload),
  ]
  yield api.test(
      'ended-and-invalid-siblings-fallback-immediately',
      _current_build(),
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_search_results(
          [
              _sibling(build_id=_SIBLING_ID + idx, status=status)
              for idx, (status, _, _) in enumerate(invalid_siblings)
          ],
          step_name=_SEARCH_STEP,
      ),
      *[
          api.buildbucket.simulated_get(
              _sibling(build_id=_SIBLING_ID + idx, status=status, sa=sa,
                       output_cache=payload),
              step_name=_get_step(build_id=_SIBLING_ID + idx),
          ) for idx, (status, sa, payload) in enumerate(invalid_siblings)
      ],
      api.post_check(
          lambda check, steps: check(not any('attempt-2' in s for s in steps))),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'search-rpc-error-falls-back',
      _current_build(),
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_batch_search_output(rpc_err,
                                                    step_name=_SEARCH_STEP),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'poll-timeout-falls-back',
      _current_build(),
      api.time.step(1500),
      api.properties(expect_build=True),
      api.cros_version.workspace_version('R126-15870.0.0'),
      api.buildbucket.simulated_search_results(
          [
              _sibling(status=bb_common_pb2.STARTED,
                       output_cache=started_payload)
          ],
          step_name=_SEARCH_STEP,
      ),
      api.buildbucket.simulated_get(
          _sibling(status=bb_common_pb2.STARTED, output_cache=started_payload),
          step_name=_get_step(attempt=1),
      ),
      api.post_process(post_process.DropExpectation),
  )
