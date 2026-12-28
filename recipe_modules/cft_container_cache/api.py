# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Authenticated Buildbucket cache for CFT test service containers.

ChromeOS orchestrators (e.g. cq-orchestrator, release-main-orchestrator,
snapshot-orchestrator) schedule many board builds in parallel from the same
source tree. Because CFT test-service containers (cros-dut, cros-provision,
etc.) depend only on the CrOS version and public/private manifest visibility,
this module lets one child build ("producer") build them and publish the
resulting BuildTestServiceContainersResponse to its own Buildbucket
output.properties. Other child builds scheduled by the same parent orchestrator
("siblings") discover matching producers via Buildbucket, verify they share the
exact same parent build (ancestor_ids[-1]), project, manifest visibility tag,
and service account, and adopt the published metadata instead of rebuilding.
"""

from typing import Callable, List, Optional, Tuple

from google.protobuf import json_format

from PB.chromite.api.test import BuildTestServiceContainersResponse
from PB.chromiumos.builder_config import BuilderConfig
from PB.go.chromium.org.luci.buildbucket.proto import (builder_common as
                                                       builder_common_pb2)
from PB.go.chromium.org.luci.buildbucket.proto import (builds_service as
                                                       builds_service_pb2)
from PB.go.chromium.org.luci.buildbucket.proto import common as bb_common_pb2
from recipe_engine import recipe_api

_TAG_KEY = 'cft_container_cache'
_PROPERTY_KEY = 'cft_container_cache'
_SEARCH_FIELDS = (
    'id',
    'builder',
    'status',
    'tags',
    'infra.backend.config',
    'infra.swarming.task_service_account',
)
_GET_FIELDS = (
    'id',
    'builder',
    'status',
    'output.properties',
    'infra.backend.config',
    'infra.swarming.task_service_account',
)
_TIMEOUT_SECS = 25 * 60
_POLL_INTERVAL_SECS = 60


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


def _candidate_poll_order(candidate) -> int:
  """Return an ascending sort key so the best sibling builds are polled first.

  Lower values are polled earlier:
    0: SUCCESS builds (most likely to already have a completed cache payload).
    1: In-progress builds (not yet ended; may complete while we poll).
    2: Other ended builds (FAILURE/CANCELED; still checked once in case
       containers succeeded and were published before a later step failed).
  """
  if candidate.status == bb_common_pb2.SUCCESS:
    return 0
  if not candidate.status & bb_common_pb2.ENDED_MASK:
    return 1
  return 2


def _parse_cache_response(
    build) -> Optional[BuildTestServiceContainersResponse]:
  """Parse a completed container cache response from output.properties."""
  output_props = json_format.MessageToDict(build.output.properties)
  cache_entry = output_props.get(_PROPERTY_KEY)
  if not isinstance(cache_entry, dict):
    return None
  if cache_entry.get('status') != 'completed':
    return None
  response_dict = cache_entry.get('response')
  if not isinstance(response_dict, dict):
    return None
  try:
    response = json_format.ParseDict(
        response_dict,
        BuildTestServiceContainersResponse(),
        ignore_unknown_fields=True,
    )
  except (json_format.ParseError, TypeError, ValueError):
    return None
  if not _is_valid_cache_response(response):
    return None
  return response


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

  def _find_matching_siblings(self, parent_id: int, cache_scope: str,
                              current_sa: str):
    """Search Buildbucket for sibling child builds sharing the cache key.

    Omits a bucket filter so CQ orchestrator children across board and partner
    buckets still share containers; exact service account equality isolates
    postsubmit from chromiumos builds under snapshot-orchestrator. Keeps the
    runtime tag filter in BuildPredicate so large orchestrators (129+ release
    children) do not truncate at Buildbucket's 100-build default page size.
    """
    current_build = self.m.buildbucket.build
    expected_tag = bb_common_pb2.StringPair(key=_TAG_KEY, value=cache_scope)
    predicate = builds_service_pb2.BuildPredicate(
        child_of=parent_id,
        builder=builder_common_pb2.BuilderID(
            project=current_build.builder.project),
        tags=[expected_tag],
    )
    candidates = self.m.buildbucket.search(
        predicate,
        fields=_SEARCH_FIELDS,
        step_name='search sibling cache builds',
    )
    matching = [
        candidate for candidate in candidates
        if candidate.id != current_build.id and expected_tag in candidate.tags
        and _build_service_account(candidate) == current_sa
    ]
    matching.sort(key=_candidate_poll_order)
    return matching

  def _poll_siblings_once(
      self,
      pending_ids: List[int],
      current_sa: str,
  ) -> Tuple[Optional[int], Optional[BuildTestServiceContainersResponse],
             List[int]]:
    """Check each pending sibling build once via buildbucket.get."""
    next_pending_ids = []
    for candidate_id in pending_ids:
      try:
        full_build = self.m.buildbucket.get(
            candidate_id,
            fields=_GET_FIELDS,
            step_name=f'get sibling {candidate_id}',
        )
      except recipe_api.StepFailure:
        # Keep pending on transient RPC errors so the next poll can retry.
        next_pending_ids.append(candidate_id)
        continue

      if _build_service_account(full_build) != current_sa:
        continue
      cached_response = _parse_cache_response(full_build)
      if cached_response is not None:
        return candidate_id, cached_response, []
      if not full_build.status & bb_common_pb2.ENDED_MASK:
        next_pending_ids.append(candidate_id)

    return None, None, next_pending_ids

  def _get_cached_containers(
      self,
      parent_id: int,
      cache_scope: str,
      current_sa: str,
      timeout: int = _TIMEOUT_SECS,
      interval: int = _POLL_INTERVAL_SECS,
  ) -> Optional[BuildTestServiceContainersResponse]:
    """Look up and poll authenticated sibling builds for cached containers."""
    with self.m.step.nest(
        'cached container info from buildbucket') as presentation:
      try:
        candidates = self._find_matching_siblings(parent_id, cache_scope,
                                                  current_sa)
      except recipe_api.StepFailure as err:
        presentation.step_summary_text = (
            f'sibling cache search failed ({err}), building fresh')
        return None

      if not candidates:
        presentation.step_summary_text = (
            'no matching sibling cache producers, building fresh')
        return None

      pending_ids = [candidate.id for candidate in candidates]
      start_time = self.m.time.time()
      attempt_counter = 1
      while pending_ids:
        with self.m.step.nest(
            f'attempt-{attempt_counter}') as interval_presentation:
          matched_id, cached_response, pending_ids = self._poll_siblings_once(
              pending_ids, current_sa)
          if cached_response is not None:
            interval_presentation.step_summary_text = (
                f'cached container found from build {matched_id} '
                f'in attempt-{attempt_counter}')
            presentation.step_summary_text = (
                f'cached test container found from build {matched_id}')
            return cached_response

          if not pending_ids:
            msg = ('all matching producers ended without a valid cache '
                   'payload, building fresh')
            interval_presentation.step_summary_text = msg
            presentation.step_summary_text = msg
            return None

          interval_presentation.step_summary_text = (
              f'no cached container found in attempt-{attempt_counter}')

        remaining = timeout - (self.m.time.time() - start_time)
        if remaining <= 0:
          break
        self.m.time.sleep(min(interval, remaining))
        attempt_counter += 1

      presentation.step_summary_text = (
          'no cached container found at timeout, building fresh')
      return None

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

  def get_or_build(
      self,
      builder_config: BuilderConfig,
      build_fn: Callable[[], BuildTestServiceContainersResponse],
  ) -> BuildTestServiceContainersResponse:
    """Return cached sibling containers, or call `build_fn` and publish."""
    parent_id, cache_scope, current_sa = self._bb_cache_context(builder_config)
    if parent_id:
      cached_response = self._get_cached_containers(parent_id, cache_scope,
                                                    current_sa)
      if cached_response is not None:
        return cached_response
      self._publish_started(cache_scope)

    response = build_fn()
    if parent_id:
      self._publish_completed(response)
    return response
