# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Cache for CFT test service container metadata across sibling child builds.

ChromeOS orchestrators (e.g. cq-orchestrator, release-main-orchestrator,
snapshot-orchestrator) schedule many board builds in parallel from the same
source tree. Because CFT test-service containers (cros-dut, cros-provision,
etc.) depend only on the CrOS version and public/private manifest visibility,
this module lets one child build ("producer") build them and share the
resulting BuildTestServiceContainersResponse with the other child builds of the
same orchestrator ("siblings").
"""

import json
from typing import Callable, Optional, Tuple

from google.protobuf import json_format

from PB.chromite.api.test import BuildTestServiceContainersResponse
from PB.chromiumos.builder_config import BuilderConfig
from recipe_engine import recipe_api

_TAG_KEY = 'cft_container_cache'
_PROPERTY_KEY = 'cft_container_cache'


def _build_service_account(build) -> str:
  """Return the service account for a Buildbucket build, or '' if absent."""
  if build.infra.swarming.task_service_account:
    return build.infra.swarming.task_service_account
  if 'service_account' in build.infra.backend.config:
    service_account = build.infra.backend.config['service_account']
    if isinstance(service_account, str) and service_account:
      return service_account
  return ''


def _is_valid_cache_response(
    response: BuildTestServiceContainersResponse) -> bool:
  """Return whether `response` has at least one container and all succeeded."""
  return bool(response.results) and all(
      result.HasField('success') for result in response.results)


class CftContainerCacheApi(recipe_api.RecipeApi):
  """Cache CFT container build metadata across sibling child builds."""

  def _should_run_cft_cache_build(self) -> bool:
    """Determine whether the CFT cache build should be triggered."""
    # TODO(b/341969820): This check is to avoid missing tests as changes to
    # unify ebuilds landed in this version. Eventually we'll never see builds
    # older than this and it could be removed.
    return (self.m.cros_version.version.milestone > 126 or
            (self.m.cros_version.version.milestone == 126 and
             self.m.cros_version.version.is_after('15870.0.0')))

  def _bb_cache_context(
      self, builder_config: BuilderConfig) -> Tuple[Optional[int], str, str]:
    """Return Buildbucket cache key fields, or (None, '', '') if ineligible.

    Returns (parent_id, cache_scope, service_account) when the build is
    eligible for Buildbucket CFT container caching: supported CrOS version,
    non-empty ancestor_ids, not launched by led, and non-empty service account.
    """
    current_build = self.m.buildbucket.build
    if (not self._should_run_cft_cache_build() or
        not current_build.ancestor_ids or self.m.led.launched_by_led or
        current_build.infra.led.shadowed_bucket):
      return None, '', ''
    current_sa = _build_service_account(current_build)
    if not current_sa:
      return None, '', ''
    public = builder_config.general.manifest == BuilderConfig.General.PUBLIC
    cache_scope = 'public' if public else 'private'
    return current_build.ancestor_ids[-1], cache_scope, current_sa

  def _publish_started(self, cache_scope: str) -> None:
    """Tag this build as a CFT cache producer and publish status='started'."""
    self.m.cros_tags.add_tags_to_current_build(**{_TAG_KEY: cache_scope})
    self.m.easy.set_properties_step(
        step_name='publish container cache status: started',
        **{_PROPERTY_KEY: {
            'status': 'started'
        }},
    )

  def _publish_completed(self,
                         response: BuildTestServiceContainersResponse) -> None:
    """Publish status='completed' when `response` has all-successful results."""
    if not _is_valid_cache_response(response):
      return
    self.m.easy.set_properties_step(
        step_name='publish container cache status: completed',
        **{
            _PROPERTY_KEY: {
                'status': 'completed',
                'response': json_format.MessageToDict(response),
            }
        },
    )

  def _read_container_info_gcs_file(
      self, gs_path) -> Optional[BuildTestServiceContainersResponse]:
    """Read a GCS cache file and parse it if status is 'completed'."""
    with self.m.step.nest('reading cached container info from gs path: ' +
                          gs_path) as presentation:
      response = self.m.gsutil.cat(
          gs_path,
          stdout=self.m.raw_io.output_text(name='cat results',
                                           add_output_log=True),
          ok_ret=(0, 1),
          use_retry_wrapper=True,
      )
      presentation.logs['cached container gcs'] = response.stdout
      if response.stdout:
        try:
          response_json = json.loads(response.stdout.strip())
          status = response_json.get('status')
          if status == 'completed':
            builder_response = BuildTestServiceContainersResponse()
            builder_response = json_format.Parse(response.stdout,
                                                 builder_response,
                                                 ignore_unknown_fields=True)
            return builder_response
          presentation.step_summary_text = "status: '{}'".format(status)
        except json.JSONDecodeError as e:  # pragma: no cover
          presentation.step_summary_text = "JSON decoding failed: '{}'".format(
              str(e))
        except Exception as e:  # pragma: no cover # pylint: disable=broad-except
          presentation.step_summary_text = "Unexpected error: '{}'".format(
              str(e))
      return None

  def _get_cached_container_metadata_gcs(
      self, gs_path, timeout,
      interval) -> Optional[BuildTestServiceContainersResponse]:
    """Poll GCS files under `gs_path` for cached container metadata."""
    with self.m.step.nest('cached container info from gcs') as presentation:
      start_time = self.m.time.time()
      attempt_counter = 1
      # Run the loop for {timeout} seconds at {interval} seconds.
      while self.m.time.time() - start_time < timeout:
        with self.m.step.nest(
            'attempt-{}'.format(attempt_counter)) as interval_presentation:
          try:
            response = self.m.gsutil.list(
                gs_path,
                timeout=1 * 60,
                stdout=self.m.raw_io.output_text(name='ls results',
                                                 add_output_log=True),
                ok_ret=(0, 1),
            )
          except recipe_api.StepFailure as e:
            interval_presentation.step_summary_text = (
                "Attempt failed due to unexpected error: '{}'".format(e))
            self.m.time.sleep(interval, with_step=True)
            attempt_counter = attempt_counter + 1
            continue
          if response.stdout:
            for uri in response.stdout.split():
              container_info = self._read_container_info_gcs_file(uri)
              if container_info:
                interval_presentation.step_summary_text = (
                    'cached container found in attempt-{}'.format(
                        attempt_counter))
                presentation.step_summary_text = (
                    "cached test container found at :'{}'".format(uri))
                presentation.logs['related gcs files'] = response.stdout
                return container_info
          else:
            msg = ('no files present, builder should build fresh container '
                   'and upload to gcs')
            interval_presentation.step_summary_text = msg
            presentation.step_summary_text = msg
            return None
          self.m.time.sleep(interval)
          interval_presentation.step_summary_text = (
              'no cached container found in attempt-{}'.format(attempt_counter))
          attempt_counter = attempt_counter + 1

      presentation.step_summary_text = (
          'no cached container found at timeout, builder should build fresh '
          'container and upload to gcs')
      return None

  def _cft_container_cache_path(self, parent_build_id, public, is_cq):
    """Return the GCS directory path for cached CFT container metadata."""
    parts = ['cft-container-json']
    if is_cq:
      parts.append('cq')
    parts.append('public' if public else 'private')
    parts.append(parent_build_id)
    return self.m.path.join(*parts)

  def _update_container_info_gcs(self, status, parent_build_id, public,
                                 build_test_container_response=None,
                                 is_cq=False):
    """Upload container build progress and metadata to GCS."""
    with self.m.step.nest('update test service container build progress as: ' +
                          status) as presentation:
      if build_test_container_response:
        container_build_update = json_format.MessageToDict(
            build_test_container_response)
        container_build_update['status'] = status
      else:
        container_build_update = {'status': status}

      build_id = self.m.buildbucket.build.id or 'led'
      with self.m.step.nest('writing update to local file'):
        tmp_dir = self.m.path.mkdtemp(prefix='cft-builder-json')
        file_path = tmp_dir.joinpath(str(build_id) + '.json')
        self.m.file.write_json('Writing response', file_path,
                               container_build_update)
      gs_path = self.m.path.join(
          self._cft_container_cache_path(parent_build_id, public, is_cq),
          str(build_id) + '.json')
      gs_bucket = ('staging-chromeos-image-archive'
                   if self.m.cros_infra_config.is_staging else
                   'chromeos-image-archive')
      self.m.gsutil.upload(file_path, gs_bucket, gs_path)
      presentation.logs['gs upload path'] = f'gs://{gs_bucket}/{gs_path}'

  def get_or_build(
      self,
      builder_config: BuilderConfig,
      build_fn: Callable[[], BuildTestServiceContainersResponse],
  ) -> BuildTestServiceContainersResponse:
    """Return cached sibling containers, or call `build_fn` and publish."""
    parent_build_id = self.m.cros_tags.get_single_value(
        'parent_buildbucket_id') or 'led-launch-' + self.m.uuid.random()
    public = builder_config.general.manifest == BuilderConfig.General.PUBLIC
    is_cq = builder_config.id.type == BuilderConfig.Id.CQ
    gs_bucket = ('staging-chromeos-image-archive'
                 if self.m.cros_infra_config.is_staging else
                 'chromeos-image-archive')
    cached_container_gs_path = (
        f'gs://{gs_bucket}/' +
        self._cft_container_cache_path(parent_build_id, public, is_cq))
    # If test train then reduce it to 5 seconds to explore all code paths for
    # 100% code coverage.
    timeout = 1 * 25 * 60 if self.m.cros_tags.get_single_value(
        'parent_buildbucket_id') else 5
    interval = 1 * 60 if self.m.cros_tags.get_single_value(
        'parent_buildbucket_id') else 1

    cft_cache_build_enabled = self._should_run_cft_cache_build()
    bb_parent_id, bb_cache_scope, _ = self._bb_cache_context(builder_config)

    response = None
    if cft_cache_build_enabled:
      response = self._get_cached_container_metadata_gcs(
          gs_path=cached_container_gs_path, timeout=timeout, interval=interval)
    if response is None:
      if cft_cache_build_enabled:
        self._update_container_info_gcs(
            status='started',
            parent_build_id=parent_build_id,
            public=public,
            build_test_container_response=None,
            is_cq=is_cq,
        )
      if bb_parent_id:
        self._publish_started(bb_cache_scope)
      response = build_fn()
      if cft_cache_build_enabled:
        self._update_container_info_gcs(
            status='completed',
            parent_build_id=parent_build_id,
            public=public,
            build_test_container_response=response,
            is_cq=is_cq,
        )
      if bb_parent_id:
        self._publish_completed(response)
    return response
