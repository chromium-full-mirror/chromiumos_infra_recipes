#!/usr/bin/env vpython3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

# [VPYTHON:BEGIN]
# python_version: "3.11"
# wheel: <
#   name: "infra/python/wheels/requests-py3"
#   version: "version:2.31.0"
# >
# wheel: <
#   name: "infra/python/wheels/urllib3-py2_py3"
#   version: "version:1.26.6"
# >
# wheel: <
#   name: "infra/python/wheels/certifi-py2_py3"
#   version: "version:2021.5.30"
# >
# wheel: <
#   name: "infra/python/wheels/charset_normalizer-py3"
#   version: "version:2.0.4"
# >
# wheel: <
#   name: "infra/python/wheels/idna-py2_py3"
#   version: "version:2.10"
# >
# [VPYTHON:END]

"""Conditionally updates GCS firmware LATEST and builder pointer files.

Reads each target pointer object from GCS with its generation number, compares
the existing value against the candidate value using monotonic version and
branch-precedence rules, and writes only when the candidate strictly wins using
GCS `ifGenerationMatch` optimistic concurrency.
"""

import argparse
from collections.abc import Mapping, Sequence
from concurrent import futures
import dataclasses
import http
import json
from pathlib import Path
import re
import sys
import threading
from typing import Any
from urllib import parse as urllib_parse

import requests
from requests import adapters
from urllib3.util import retry

_STORAGE_API_BASE = 'https://storage.googleapis.com'
_CACHE_CONTROL_NO_CACHE = 'no-cache, max-age=0'
_MULTIPART_BOUNDARY = 'firmware_pointer_upload_boundary'

# GCS multipart uploads require an exact case-sensitive match between the
# metadata part's `contentType` field and the media part's `Content-Type`.
_POINTER_CONTENT_TYPE = 'text/plain; charset=utf-8'

# Bound per-HTTP-request duration so stalled connections retry instead of
# hanging the build step; 60s covers slow GCS metadata lookups with wide margin.
_HTTP_TIMEOUT_SECONDS = 60

# Retries transient GCS 408/429/5xx responses; 5 attempts (~15s total backoff)
# covers brief regional storage hiccups without masking permanent failures.
_HTTP_RETRY_ATTEMPTS = 5
_HTTP_RETRY_BACKOFF_FACTOR = 1
_HTTP_RETRY_STATUS_CODES = (
    http.HTTPStatus.REQUEST_TIMEOUT,
    http.HTTPStatus.TOO_MANY_REQUESTS,
    http.HTTPStatus.INTERNAL_SERVER_ERROR,
    http.HTTPStatus.BAD_GATEWAY,
    http.HTTPStatus.SERVICE_UNAVAILABLE,
    http.HTTPStatus.GATEWAY_TIMEOUT,
)

# Caps optimistic-concurrency retries on 412 Precondition Failed when concurrent
# builders race on the same pointer; 5 attempts handles multi-branch overlap
# without looping indefinitely on pathological contention.
_MAX_PRECONDITION_ATTEMPTS = 5

# Limits parallel GCS requests to keep ~250 target updates under a few seconds
# without exhausting local sockets or triggering per-bucket rate limits.
_MAX_CONCURRENT_UPDATES = 16

# Precedence tiers for AP/ANDROID builder pointers (higher wins):
# dedicated board .B > milestone .B > nightly ToT milestone postsubmit > other.
_AP_BOARD_BRANCH_TIER = 3
_AP_MILESTONE_BRANCH_TIER = 2
_AP_POSTSUBMIT_TIER = 1

# Precedence tiers for EC (incl. ISH and FPMCU) builder pointers (higher wins):
# Zephyr milestone .B > legacy milestone .B > Zephyr ToT milestone postsubmit >
# legacy ToT milestone postsubmit > board .B fallback > other. Keeping Zephyr
# above legacy prevents dual-built targets (e.g. bloonchipper) from flapping
# back to legacy EC-OS when a new milestone cuts before Zephyr finishes.
_EC_ZEPHYR_MILESTONE_BRANCH_TIER = 5
_EC_LEGACY_MILESTONE_BRANCH_TIER = 4
_EC_ZEPHYR_POSTSUBMIT_TIER = 3
_EC_LEGACY_POSTSUBMIT_TIER = 2
_EC_BOARD_BRANCH_TIER = 1

_UNKNOWN_BUILDER_TIER = 0
_PREFERRED_TIE_BREAKER = 1
_DEFAULT_TIE_BREAKER = 0

_BUCKET_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$', re.ASCII)
_POINTER_VALUE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$', re.ASCII)
_LATEST_VERSION_RE = re.compile(r'^(?P<version>\d+\.\d+\.\d+)$', re.ASCII)
_VERSION_RE = re.compile(r'^(?P<version>\d+(?:\.\d+)*)$', re.ASCII)
_MILESTONE_BRANCH_RE = re.compile(
    r"""
    ^firmware-
    (?P<kind>ap|ec|ec-legacy)-
    R(?P<milestone>\d+)-
    (?P<branch_version>\d+(?:\.\d+)*)\.B$
    """,
    re.VERBOSE | re.ASCII,
)
_MILESTONE_POSTSUBMIT_RE = re.compile(
    r"""
    ^firmware-
    (?P<kind>ap|ec|ec-legacy)-
    R(?P<milestone>\d+)-postsubmit$
    """,
    re.VERBOSE | re.ASCII,
)
_BOARD_BRANCH_RE = re.compile(
    r"""
    ^firmware-
    # Exclude milestone branches (ap, ec, ec-legacy, legacy android-R*, and
    # pre-split R*) so only dedicated board .B branches match here.
    (?!ap-R\d+-|ec-R\d+-|ec-legacy-R\d+-|android-R\d+-|R\d+-)
    [A-Za-z0-9._-]+-(?P<branch_version>\d+(?:\.\d+)*)\.B$
    """,
    re.VERBOSE | re.ASCII,
)
_VALID_POINTER_KINDS = frozenset({'LATEST', 'AP', 'ANDROID', 'EC'})


@dataclasses.dataclass(frozen=True)
class ObjectState:
  """Current contents and generation of a GCS pointer object.

  Attributes:
    content: Stripped text body of the object, or None when the object does not
      exist in GCS.
    generation: GCS object generation string, or '0' when missing.
  """

  content: str | None
  generation: str


@dataclasses.dataclass(frozen=True, order=True)
class BuilderRank:
  """Comparable precedence rank for a firmware builder name.

  Attributes:
    tier: Primary precedence tier; higher tiers always beat lower tiers.
    version_parts: Parsed milestone or branch version tuple within the tier.
    preference: Tie-breaker within the same tier and version (for example,
      `-target-` board branch builders).
  """

  tier: int
  version_parts: tuple[int, ...]
  preference: int


@dataclasses.dataclass(frozen=True)
class PointerUpdate:
  """Single requested GCS pointer update.

  Attributes:
    kind: Pointer classification ('LATEST', 'AP', 'ANDROID', or 'EC').
    object_path: Object path relative to the bucket root.
    value: Candidate version or builder name to store.
  """

  kind: str
  object_path: str
  value: str


@dataclasses.dataclass(frozen=True)
class PointerUpdateResult:
  """Outcome of applying a single conditional GCS pointer update.

  Attributes:
    object_path: Object path relative to the bucket root.
    status: Result tag ('updated' or 'skipped').
    previous_value: Existing GCS pointer value before this attempt, or None
      when the object did not exist.
    candidate_value: Validated candidate pointer value requested.
  """

  object_path: str
  status: str
  previous_value: str | None
  candidate_value: str


def parse_version(version_text: str) -> tuple[int, ...] | None:
  """Parses a dotted numeric version string into a tuple of integers.

  Args:
    version_text: Version string such as '16905.2.7' or '14505'.

  Returns:
    Tuple of integer components, or None if `version_text` is not dotted digits.
  """
  match = _VERSION_RE.fullmatch(version_text.strip())
  if not match:
    return None
  return tuple(int(part) for part in match.group('version').split('.'))


def _rank_board_branch(normalized_name: str, tier: int) -> BuilderRank | None:
  """Computes precedence rank for a dedicated board `.B` branch builder.

  Args:
    normalized_name: Builder name with any leading `staging-` prefix stripped.
    tier: Precedence tier assigned to board `.B` branches for the pointer kind.

  Returns:
    Comparable `BuilderRank` if `normalized_name` matches a board branch, or
    None otherwise.
  """
  board_match = _BOARD_BRANCH_RE.fullmatch(normalized_name)
  if not board_match:
    return None
  version_parts = parse_version(board_match.group('branch_version')) or ()
  if '-target-' in normalized_name:
    preference = _PREFERRED_TIE_BREAKER
  else:
    preference = _DEFAULT_TIE_BREAKER
  return BuilderRank(
      tier=tier,
      version_parts=version_parts,
      preference=preference,
  )


def _rank_ap_builder(normalized_name: str) -> BuilderRank:
  """Computes precedence rank for AP and ANDROID builder pointers.

  Dedicated board `.B` branches outrank milestone `.B` branches, which outrank
  nightly ToT milestone `-postsubmit` builders.

  Args:
    normalized_name: Builder name with any leading `staging-` prefix stripped.

  Returns:
    Comparable `BuilderRank` for AP/ANDROID precedence checks.
  """
  board_rank = _rank_board_branch(normalized_name, _AP_BOARD_BRANCH_TIER)
  if board_rank is not None:
    return board_rank

  milestone_match = _MILESTONE_BRANCH_RE.fullmatch(normalized_name)
  if milestone_match and milestone_match.group('kind') == 'ap':
    milestone = int(milestone_match.group('milestone'))
    branch_parts = parse_version(milestone_match.group('branch_version')) or ()
    return BuilderRank(
        tier=_AP_MILESTONE_BRANCH_TIER,
        version_parts=(milestone, *branch_parts),
        preference=_DEFAULT_TIE_BREAKER,
    )

  postsubmit_match = _MILESTONE_POSTSUBMIT_RE.fullmatch(normalized_name)
  if postsubmit_match and postsubmit_match.group('kind') == 'ap':
    milestone = int(postsubmit_match.group('milestone'))
    return BuilderRank(
        tier=_AP_POSTSUBMIT_TIER,
        version_parts=(milestone,),
        preference=_DEFAULT_TIE_BREAKER,
    )

  return BuilderRank(
      tier=_UNKNOWN_BUILDER_TIER,
      version_parts=(),
      preference=_DEFAULT_TIE_BREAKER,
  )


def _rank_ec_builder(normalized_name: str) -> BuilderRank:
  """Computes precedence rank for EC (including ISH and FPMCU) builder pointers.

  Milestone `.B` branches outrank nightly ToT milestone `-postsubmit` builders,
  which outrank board-branch fallbacks. Within each group, Zephyr EC
  (`firmware-ec-R*`) outranks legacy EC (`firmware-ec-legacy-R*`) across
  milestones so dual-built targets do not flap back to legacy EC-OS on branch
  cuts.

  Args:
    normalized_name: Builder name with any leading `staging-` prefix stripped.

  Returns:
    Comparable `BuilderRank` for EC precedence checks.
  """
  milestone_match = _MILESTONE_BRANCH_RE.fullmatch(normalized_name)
  if milestone_match and milestone_match.group('kind') in ('ec', 'ec-legacy'):
    milestone = int(milestone_match.group('milestone'))
    branch_parts = parse_version(milestone_match.group('branch_version')) or ()
    if milestone_match.group('kind') == 'ec':
      tier = _EC_ZEPHYR_MILESTONE_BRANCH_TIER
    else:
      tier = _EC_LEGACY_MILESTONE_BRANCH_TIER
    return BuilderRank(
        tier=tier,
        version_parts=(milestone, *branch_parts),
        preference=_DEFAULT_TIE_BREAKER,
    )

  postsubmit_match = _MILESTONE_POSTSUBMIT_RE.fullmatch(normalized_name)
  if postsubmit_match and postsubmit_match.group('kind') in ('ec', 'ec-legacy'):
    milestone = int(postsubmit_match.group('milestone'))
    if postsubmit_match.group('kind') == 'ec':
      tier = _EC_ZEPHYR_POSTSUBMIT_TIER
    else:
      tier = _EC_LEGACY_POSTSUBMIT_TIER
    return BuilderRank(
        tier=tier,
        version_parts=(milestone,),
        preference=_DEFAULT_TIE_BREAKER,
    )

  board_rank = _rank_board_branch(normalized_name, _EC_BOARD_BRANCH_TIER)
  if board_rank is not None:
    return board_rank

  return BuilderRank(
      tier=_UNKNOWN_BUILDER_TIER,
      version_parts=(),
      preference=_DEFAULT_TIE_BREAKER,
  )


def rank_builder(pointer_kind: str, builder_name: str) -> BuilderRank:
  """Computes the precedence rank of `builder_name` for `pointer_kind`.

  Returns `_UNKNOWN_BUILDER_TIER` for syntactically invalid values so corrupt
  existing GCS pointers can be repaired by valid candidates.

  Args:
    pointer_kind: One of 'AP', 'ANDROID', or 'EC'.
    builder_name: Builder directory name (optionally prefixed with `staging-`).

  Returns:
    Comparable `BuilderRank` where larger values win.

  Raises:
    ValueError: If `pointer_kind` is not recognized.
  """
  if pointer_kind not in ('AP', 'ANDROID', 'EC'):
    raise ValueError(f'Unsupported builder pointer kind: {pointer_kind}')
  stripped = builder_name.strip()
  if not _POINTER_VALUE_RE.fullmatch(stripped) or '..' in stripped:
    return BuilderRank(
        tier=_UNKNOWN_BUILDER_TIER,
        version_parts=(),
        preference=_DEFAULT_TIE_BREAKER,
    )
  normalized_name = stripped.removeprefix('staging-')
  if pointer_kind in ('AP', 'ANDROID'):
    return _rank_ap_builder(normalized_name)
  return _rank_ec_builder(normalized_name)


def validate_candidate(pointer_kind: str, candidate_value: str) -> str:
  """Validates a candidate pointer value and returns it stripped.

  Enforces the same pointer syntax as `cros-fw-provision`'s
  `validatePointerValue` (`^[A-Za-z0-9][A-Za-z0-9._-]*$` without `..`),
  requires 3-segment dotted ASCII versions for `LATEST` (matching
  `cros-fw-provision`'s `versionedDirRe`), and rejects unrecognized (tier 0)
  builder names.

  Args:
    pointer_kind: One of 'LATEST', 'AP', 'ANDROID', or 'EC'.
    candidate_value: Candidate version or builder name.

  Returns:
    Stripped candidate value.

  Raises:
    ValueError: If `pointer_kind` is unsupported, `candidate_value` fails
      syntax validation, a `LATEST` candidate is not a 3-segment ASCII version,
      or a builder candidate is unrecognized (tier 0).
  """
  if pointer_kind not in _VALID_POINTER_KINDS:
    raise ValueError(f'Unsupported pointer kind: {pointer_kind}')

  candidate = candidate_value.strip()
  if not _POINTER_VALUE_RE.fullmatch(candidate) or '..' in candidate:
    raise ValueError(f'Invalid pointer value {candidate_value!r}')

  if pointer_kind == 'LATEST':
    if not _LATEST_VERSION_RE.fullmatch(candidate):
      raise ValueError(f'Invalid LATEST version {candidate_value!r}')
    return candidate

  if rank_builder(pointer_kind, candidate).tier == _UNKNOWN_BUILDER_TIER:
    raise ValueError(
        f'Unrecognized {pointer_kind} builder name {candidate_value!r}')
  return candidate


def _validate_bucket_name(bucket: Any) -> str:
  """Validates a GCS bucket name from the input payload.

  Args:
    bucket: Raw bucket value from JSON input.

  Returns:
    Validated GCS bucket name.

  Raises:
    ValueError: If `bucket` is not a valid GCS bucket name string.
  """
  if not isinstance(
      bucket, str) or not _BUCKET_NAME_RE.fullmatch(bucket) or '..' in bucket:
    raise ValueError(f'Invalid GCS bucket name {bucket!r}')
  return bucket


def _validate_object_path(object_path: Any) -> str:
  """Validates a relative GCS object path from the input payload.

  Args:
    object_path: Raw object path value from JSON input.

  Returns:
    Validated relative GCS object path.

  Raises:
    ValueError: If `object_path` is not a string, is empty, has leading,
      trailing, or empty path segments, or contains unsafe segment characters.
  """
  if not isinstance(object_path, str) or not object_path:
    raise ValueError(f'Invalid GCS object path {object_path!r}')
  segments = object_path.split('/')
  for segment in segments:
    if not _POINTER_VALUE_RE.fullmatch(segment) or '..' in segment:
      raise ValueError(f'Invalid GCS object path {object_path!r}')
  return object_path


def should_update_pointer(
    pointer_kind: str,
    existing_value: str | None,
    candidate_value: str,
) -> bool:
  """Determines whether `candidate_value` should replace `existing_value`.

  Args:
    pointer_kind: One of 'LATEST', 'AP', 'ANDROID', or 'EC'.
    existing_value: Existing GCS object text, or None if the object is absent.
    candidate_value: Candidate version or builder name.

  Returns:
    True when the pointer should be written, False when it should be skipped.

  Raises:
    ValueError: If `pointer_kind` is unsupported, `candidate_value` fails
      syntax validation, a `LATEST` candidate is not a 3-segment ASCII version,
      or a builder candidate is unrecognized.
  """
  candidate = validate_candidate(pointer_kind, candidate_value)
  if existing_value is None:
    return True

  existing = existing_value.strip()
  if existing == candidate:
    return False

  if pointer_kind == 'LATEST':
    if not _LATEST_VERSION_RE.fullmatch(existing):
      return True
    candidate_parts = tuple(int(part) for part in candidate.split('.'))
    existing_parts = tuple(int(part) for part in existing.split('.'))
    return candidate_parts > existing_parts

  return rank_builder(pointer_kind,
                      candidate) > rank_builder(pointer_kind, existing)


def _decode_response_body(response: requests.Response) -> str:
  """Decodes an HTTP response body as UTF-8, replacing invalid bytes.

  Args:
    response: HTTP response returned by `requests`.

  Returns:
    Decoded response text.
  """
  return response.content.decode('utf-8', errors='replace')


def _build_multipart_body(object_path: str, value: str) -> bytes:
  """Builds a GCS JSON multipart/related upload payload.

  Args:
    object_path: Destination object name within the bucket.
    value: Plain-text pointer value to store without a trailing newline.

  Returns:
    Encoded UTF-8 multipart HTTP body.
  """
  metadata_json = json.dumps({
      'name': object_path,
      'contentType': _POINTER_CONTENT_TYPE,
      'cacheControl': _CACHE_CONTROL_NO_CACHE,
  })
  body_text = (f'--{_MULTIPART_BOUNDARY}\r\n'
               'Content-Type: application/json; charset=UTF-8\r\n\r\n'
               f'{metadata_json}\r\n'
               f'--{_MULTIPART_BOUNDARY}\r\n'
               f'Content-Type: {_POINTER_CONTENT_TYPE}\r\n\r\n'
               f'{value}\r\n'
               f'--{_MULTIPART_BOUNDARY}--\r\n')
  return body_text.encode('utf-8')


class GcsPointerClient:
  """Thread-safe GCS JSON REST client for reading and updating pointer files."""

  def __init__(self, bucket: str, access_token: str) -> None:
    """Initializes the instance."""
    self._bucket = bucket
    self._access_token = access_token
    self._thread_local = threading.local()
    self._sessions_lock = threading.Lock()
    self._sessions: list[requests.Session] = []

  def close(self) -> None:
    """Closes all thread-local HTTP sessions created by this client."""
    with self._sessions_lock:
      for session in self._sessions:
        session.close()
      self._sessions.clear()
      self._thread_local = threading.local()

  def _session(self) -> requests.Session:
    """Returns a per-thread HTTP session configured with retries."""
    session = getattr(self._thread_local, 'session', None)
    if session is None:
      session = requests.Session()
      session.headers.update({'Authorization': f'Bearer {self._access_token}'})
      retries = retry.Retry(
          total=_HTTP_RETRY_ATTEMPTS - 1,
          backoff_factor=_HTTP_RETRY_BACKOFF_FACTOR,
          status_forcelist=_HTTP_RETRY_STATUS_CODES,
          allowed_methods=['GET', 'POST'],
      )
      session.mount('https://', adapters.HTTPAdapter(max_retries=retries))
      self._thread_local.session = session
      with self._sessions_lock:
        self._sessions.append(session)
    return session

  def read_object(self, object_path: str) -> ObjectState:
    """Reads a pointer object and its current generation from GCS.

    Args:
      object_path: Object path relative to the bucket root.

    Returns:
      `ObjectState` with content and generation ('0' if missing).

    Raises:
      RuntimeError: If GCS returns an unexpected HTTP status or omits the
        generation header.
    """
    encoded_path = urllib_parse.quote(object_path, safe='')
    url = (f'{_STORAGE_API_BASE}/storage/v1/b/{self._bucket}/o/{encoded_path}'
           '?alt=media')
    response = self._session().get(
        url,
        headers={'Cache-Control': 'no-cache'},
        timeout=_HTTP_TIMEOUT_SECONDS,
    )
    if response.status_code == http.HTTPStatus.NOT_FOUND:
      return ObjectState(content=None, generation='0')
    if not response.ok:
      body = _decode_response_body(response)
      raise RuntimeError(f'GET gs://{self._bucket}/{object_path}: '
                         f'HTTP {response.status_code}: {body}')
    generation = response.headers.get('X-Goog-Generation')
    if not generation:
      raise RuntimeError(
          f'GET gs://{self._bucket}/{object_path}: missing X-Goog-Generation')
    return ObjectState(
        content=_decode_response_body(response).strip(),
        generation=generation,
    )

  def write_object(
      self,
      object_path: str,
      value: str,
      expected_generation: str,
  ) -> bool:
    """Writes a pointer object conditionally on `expected_generation`.

    Args:
      object_path: Object path relative to the bucket root.
      value: Plain-text pointer value to write.
      expected_generation: Expected current generation ('0' for create-only).

    Returns:
      True if the write succeeded, False if GCS returned 412 Precondition
      Failed because another writer updated the object concurrently.

    Raises:
      RuntimeError: If GCS returns a non-412 error status.
    """
    url = (f'{_STORAGE_API_BASE}/upload/storage/v1/b/{self._bucket}/o'
           f'?uploadType=multipart&ifGenerationMatch={expected_generation}')
    response = self._session().post(
        url,
        headers={
            'Content-Type':
                f'multipart/related; boundary={_MULTIPART_BOUNDARY}',
        },
        data=_build_multipart_body(object_path, value),
        timeout=_HTTP_TIMEOUT_SECONDS,
    )
    if response.status_code == http.HTTPStatus.PRECONDITION_FAILED:
      return False
    if not response.ok:
      body = _decode_response_body(response)
      raise RuntimeError(f'POST gs://{self._bucket}/{object_path}: '
                         f'HTTP {response.status_code}: {body}')
    return True

  def apply_update(self, update: PointerUpdate) -> PointerUpdateResult:
    """Applies one conditional pointer update with 412 retry.

    Args:
      update: Requested pointer update.

    Returns:
      `PointerUpdateResult` describing the applied transition or skip.

    Raises:
      RuntimeError: If concurrent writers cause 412 retries to be exhausted.
      ValueError: If `update` has an invalid kind or candidate pointer value.
    """
    candidate_value = validate_candidate(update.kind, update.value)
    for _ in range(_MAX_PRECONDITION_ATTEMPTS):
      current = self.read_object(update.object_path)
      if not should_update_pointer(update.kind, current.content,
                                   candidate_value):
        return PointerUpdateResult(
            object_path=update.object_path,
            status='skipped',
            previous_value=current.content,
            candidate_value=candidate_value,
        )
      if self.write_object(update.object_path, candidate_value,
                           current.generation):
        return PointerUpdateResult(
            object_path=update.object_path,
            status='updated',
            previous_value=current.content,
            candidate_value=candidate_value,
        )
    raise RuntimeError(
        f'gs://{self._bucket}/{update.object_path}: '
        f'exhausted {_MAX_PRECONDITION_ATTEMPTS} precondition retries')


def _run_update_batch(
    executor: futures.ThreadPoolExecutor,
    pointer_client: GcsPointerClient,
    updates: Sequence[PointerUpdate],
) -> list[PointerUpdateResult]:
  """Executes a batch of pointer updates concurrently on `executor`.

  Args:
    executor: Thread pool executor for parallel GCS RPCs.
    pointer_client: Thread-safe GCS pointer client.
    updates: Pre-validated pointer updates to execute in parallel.

  Returns:
    Per-pointer `PointerUpdateResult` entries as completed, or `[]` if
    `updates` is empty.
  """
  pending_futures = [
      executor.submit(pointer_client.apply_update, update) for update in updates
  ]
  results: list[PointerUpdateResult] = []
  for completed in futures.as_completed(pending_futures):
    results.append(completed.result())
  return results


def _parse_and_validate_updates(
    payload: Mapping[str, Any],
) -> list[PointerUpdate]:
  """Parses and pre-validates all requested updates from `payload`.

  Args:
    payload: Input dictionary with `updates` entries.

  Returns:
    Validated list of `PointerUpdate` entries, or `[]` when `updates` is empty.

  Raises:
    ValueError: If any entry has invalid types, object paths, kinds, or values.
  """
  updates: list[PointerUpdate] = []
  for item in payload.get('updates', ()):
    kind = item.get('kind')
    value = item.get('value')
    if not isinstance(kind, str) or not isinstance(value, str):
      raise ValueError(f'Invalid pointer update entry {item!r}')
    object_path = _validate_object_path(item.get('object_path'))
    candidate = validate_candidate(kind, value)
    updates.append(
        PointerUpdate(kind=kind, object_path=object_path, value=candidate))
  return updates


def apply_updates(
    payload: Mapping[str, Any],
    access_token: str,
    *,
    client: GcsPointerClient | None = None,
) -> list[PointerUpdateResult]:
  """Executes all pointer updates described in `payload`.

  Pre-validates the bucket and all entries before issuing any GCS RPCs. Runs
  all `LATEST` updates first and requires them to succeed before updating any
  `*-BUILDER-*` pointers so consumers never observe a builder pointer whose
  target `LATEST` file does not exist yet.

  Args:
    payload: Input dictionary with `bucket` and `updates` keys.
    access_token: OAuth2 bearer token with GCS read/write permissions.
    client: Optional prebuilt `GcsPointerClient` for testing.

  Returns:
    Per-pointer `PointerUpdateResult` entries sorted by `object_path`, or `[]`
    when `payload['updates']` is empty.

  Raises:
    RuntimeError: If any GCS read/write fails or exhausts precondition retries.
    ValueError: If `bucket` or any update entry fails validation.
  """
  bucket = _validate_bucket_name(payload.get('bucket'))
  updates = _parse_and_validate_updates(payload)
  if not updates:
    return []

  latest_updates = [update for update in updates if update.kind == 'LATEST']
  builder_updates = [update for update in updates if update.kind != 'LATEST']

  owns_client = client is None
  pointer_client = client or GcsPointerClient(bucket, access_token)
  results: list[PointerUpdateResult] = []
  worker_count = min(
      _MAX_CONCURRENT_UPDATES,
      max(len(latest_updates), len(builder_updates)),
  )
  executor = futures.ThreadPoolExecutor(max_workers=worker_count)
  cancel_futures = True
  try:
    if latest_updates:
      results.extend(
          _run_update_batch(executor, pointer_client, latest_updates))
    if builder_updates:
      results.extend(
          _run_update_batch(executor, pointer_client, builder_updates))
    cancel_futures = False
  finally:
    executor.shutdown(wait=True, cancel_futures=cancel_futures)
    if owns_client:
      pointer_client.close()
  results.sort(key=lambda result: result.object_path)
  return results


def _format_log_value(value: str | None) -> str:
  """Formats a pointer value safely for single-line build log output.

  Args:
    value: Pointer text read from GCS or requested as a candidate, or None.

  Returns:
    Human-readable single-line token (`<missing>`, `<empty>`, `repr(value)` for
    values containing control characters, or `value` itself).
  """
  if value is None:
    return '<missing>'
  if not value:
    return '<empty>'
  if any(not character.isprintable() for character in value):
    return repr(value)
  return value


def format_update_logs(results: Sequence[PointerUpdateResult]) -> list[str]:
  """Formats sorted transition log lines and a summary line for `results`.

  Logs updated transitions and non-identical skips while omitting equal
  steady-state skips to keep build logs readable.

  Args:
    results: Per-pointer update results.

  Returns:
    Log lines sorted by `object_path`, followed by a totals summary line.
  """
  sorted_results = sorted(results, key=lambda result: result.object_path)
  log_lines: list[str] = []
  updated_count = 0
  skipped_count = 0
  for result in sorted_results:
    if result.status == 'updated':
      updated_count += 1
      previous_display = _format_log_value(result.previous_value)
      log_lines.append(f'UPDATED {result.object_path}: '
                       f'{previous_display} -> {result.candidate_value}')
    else:
      skipped_count += 1
      if result.previous_value != result.candidate_value:
        previous_display = _format_log_value(result.previous_value)
        log_lines.append(
            f'SKIPPED {result.object_path}: '
            f'kept {previous_display} over {result.candidate_value}')
  log_lines.append(
      f'Updated {updated_count} pointer(s), skipped {skipped_count}.')
  return log_lines


def main(argv: Sequence[str]) -> int:
  """Runs the CLI to update GCS firmware pointer files.

  Args:
    argv: Command-line arguments excluding the program name.

  Returns:
    Process exit code (0 on success).
  """
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
      '--token-file',
      required=True,
      type=Path,
      help='File containing an OAuth2 access token for GCS.',
  )
  parser.add_argument(
      '--input-json',
      required=True,
      type=Path,
      help='JSON file containing bucket and pointer update entries.',
  )
  parsed_args = parser.parse_args(argv)
  access_token = parsed_args.token_file.read_text(encoding='utf-8').strip()
  payload = json.loads(parsed_args.input_json.read_text(encoding='utf-8'))
  results = apply_updates(payload, access_token)
  for line in format_update_logs(results):
    print(line)
  return 0


if __name__ == '__main__':
  sys.exit(main(sys.argv[1:]))
