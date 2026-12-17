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

"""Unit tests for update_gcs_pointers.py."""

from collections.abc import Mapping
from concurrent import futures
import contextlib
import email
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_gcs_pointers  # pylint: disable=wrong-import-position


class _RecordingPointerClient(update_gcs_pointers.GcsPointerClient):
  """Fake pointer client that records update order and optionally fails."""

  def __init__(self, fail_object_path: str | None = None) -> None:
    """Initializes the instance."""
    super().__init__('firmware-image-archive', 'fake-access-token')
    self.fail_object_path = fail_object_path
    self.events: list[tuple[str, str]] = []
    self._lock = threading.Lock()

  def apply_update(
      self,
      update: update_gcs_pointers.PointerUpdate,
  ) -> update_gcs_pointers.PointerUpdateResult:
    """Records `update` start/end events and optionally raises on failure."""
    with self._lock:
      self.events.append(('start', update.object_path))
    if update.object_path == self.fail_object_path:
      raise RuntimeError(f'Injected failure for {update.object_path}')
    with self._lock:
      self.events.append(('end', update.object_path))
    return update_gcs_pointers.PointerUpdateResult(
        object_path=update.object_path,
        status='updated',
        previous_value=None,
        candidate_value=update.value,
    )


def _make_response(
    status_code: int,
    body: str | bytes = '',
    headers: Mapping[str, str] | None = None,
) -> requests.Response:
  """Creates a synthetic requests.Response for testing.

  Args:
    status_code: HTTP status code.
    body: UTF-8 response body text or raw bytes.
    headers: Optional HTTP response headers.

  Returns:
    Populated `requests.Response` instance.
  """
  response = requests.Response()
  response.status_code = status_code
  raw_body = body if isinstance(body, bytes) else body.encode('utf-8')
  response._content = raw_body  # pylint: disable=protected-access
  if headers:
    response.headers.update(headers)
  return response


class PointerPrecedenceTest(unittest.TestCase):

  def test_given_missing_latest_when_checking_update_then_allows_write(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer('LATEST', None, '16905.2.7'))

  def test_given_older_latest_when_checking_newer_version_then_updates(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer('LATEST', '16905.2.6',
                                                  '16905.2.10'))

  def test_given_newer_or_equal_latest_when_checking_older_then_skips(
      self) -> None:
    self.assertFalse(
        update_gcs_pointers.should_update_pointer('LATEST', '16905.2.10',
                                                  '16905.2.7'))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer('LATEST', '16905.2.7',
                                                  '16905.2.7'))

  def test_given_corrupt_latest_when_checking_valid_version_then_repairs(
      self) -> None:
    for corrupt_version in ('bad-value', '99999', '99999.0', '16905.2.7.0'):
      with self.subTest(corrupt_version=corrupt_version):
        self.assertTrue(
            update_gcs_pointers.should_update_pointer('LATEST', corrupt_version,
                                                      '16905.2.7'))

  def test_given_invalid_latest_candidate_when_checking_then_raises(
      self) -> None:
    for invalid_version in ('not-a-version', '16905', '16905.2', '16905.2.7.0'):
      with self.subTest(invalid_version=invalid_version):
        with self.assertRaises(ValueError):
          update_gcs_pointers.should_update_pointer('LATEST', None,
                                                    invalid_version)

  def test_given_whitespace_in_candidate_when_checking_then_raises(
      self) -> None:
    with self.assertRaises(ValueError):
      update_gcs_pointers.should_update_pointer(
          'AP', None, 'firmware-brya-14505.B\r\nextra')

  def test_given_presplit_milestone_branch_when_ranking_then_not_board_tier(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'AP',
            'firmware-R126-15885.B',
            'firmware-ap-R161-postsubmit',
        ))

  def test_given_legacy_android_milestone_when_ap_milestone_runs_then_upgrades(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-android-R144-16503.2.B',
            'firmware-ap-R160-16905.2.B',
        ))

  def test_given_recut_milestone_branch_when_newer_subversion_runs_then_updates(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-ap-R158-16868.2.B',
            'firmware-ap-R158-16868.3.B',
        ))
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R158-16868.2.B',
            'firmware-ec-R158-16868.3.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R158-16868.3.B',
            'firmware-ec-R158-16868.2.B',
        ))

  def test_given_board_branches_when_comparing_target_and_subbranch_then_ranks(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'AP',
            'firmware-nissa-15217.B',
            'firmware-nissa-target-nissa-15217.B',
        ))
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'AP',
            'firmware-kukui-12573.B',
            'firmware-icarus-12574.B',
        ))

  def test_given_invalid_kind_or_slash_value_when_checking_then_raises(
      self) -> None:
    with self.assertRaises(ValueError):
      update_gcs_pointers.should_update_pointer('UNKNOWN', None, '16905.2.7')
    with self.assertRaises(ValueError):
      update_gcs_pointers.should_update_pointer('AP', None, 'bad/value')
    with self.assertRaises(ValueError):
      update_gcs_pointers.should_update_pointer('AP', None, '   ')

  def test_given_invalid_pointer_syntax_when_checking_then_raises(self) -> None:
    for invalid_value in (
        '.hidden',
        '-leading-dash',
        'firmware-brya-14505..B',
        'firmware-brya-14505.B$',
    ):
      with self.subTest(invalid_value=invalid_value):
        with self.assertRaises(ValueError):
          update_gcs_pointers.should_update_pointer('AP', None, invalid_value)
    with self.assertRaises(ValueError):
      update_gcs_pointers.should_update_pointer('LATEST', None, '١٦٩٠٥.2.7')

  def test_given_unrecognized_builder_when_checking_candidate_then_raises(
      self) -> None:
    unrecognized_cases = (
        ('AP', 'firmware-ap-postsubmit'),
        ('AP', 'firmware-R126-15885.B'),
        ('AP', 'firmware-ec-R160-16905.2.B'),
        ('ANDROID', 'firmware-android-R144-16503.2.B'),
        ('EC', 'fw-atlas-postsubmit'),
        ('EC', 'firmware-ap-R160-16905.2.B'),
    )
    for pointer_kind, builder_name in unrecognized_cases:
      with self.subTest(pointer_kind=pointer_kind, builder_name=builder_name):
        with self.assertRaises(ValueError):
          update_gcs_pointers.should_update_pointer(pointer_kind, None,
                                                    builder_name)
        with self.assertRaises(ValueError):
          update_gcs_pointers.should_update_pointer(pointer_kind,
                                                    'firmware-brya-14505.B',
                                                    builder_name)

  def test_given_android_postsubmit_when_milestone_runs_then_upgrades(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-ap-R161-postsubmit',
            'firmware-ap-R160-16905.2.B',
        ))

  def test_given_android_milestone_when_postsubmit_runs_then_skips(
      self) -> None:
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-ap-R160-16905.2.B',
            'firmware-ap-R161-postsubmit',
        ))

  def test_given_android_board_branch_when_milestone_runs_then_skips(
      self) -> None:
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-fatcat-16650.B',
            'firmware-ap-R160-16905.2.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-android-brya-14505.885.B',
            'firmware-ap-R161-postsubmit',
        ))

  def test_given_android_milestone_when_board_branch_runs_then_upgrades(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'firmware-ap-R160-16905.2.B',
            'firmware-fatcat-16650.B',
        ))

  def test_given_corrupt_existing_builder_when_checking_then_repairs(
      self) -> None:
    corrupt_values = (
        'firmware-bad/path-99999.B',
        'firmware-bad..path-99999.B',
        'firmware-bad space-99999.B',
        'firmware-bad\nline-99999.B',
    )
    for corrupt_value in corrupt_values:
      with self.subTest(corrupt_value=corrupt_value):
        self.assertTrue(
            update_gcs_pointers.should_update_pointer(
                'AP',
                corrupt_value,
                'firmware-ap-R161-postsubmit',
            ))
        self.assertTrue(
            update_gcs_pointers.should_update_pointer(
                'EC',
                corrupt_value,
                'firmware-brya-14505.B',
            ))

  def test_given_ec_milestone_when_older_milestone_runs_then_skips(
      self) -> None:
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R160-16905.2.B',
            'firmware-ec-R159-16883.2.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-legacy-R160-16905.2.B',
            'firmware-ec-legacy-R159-16883.2.B',
        ))

  def test_given_ec_milestone_when_postsubmit_or_board_runs_then_skips(
      self) -> None:
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R160-16905.2.B',
            'firmware-ec-R161-postsubmit',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-legacy-R160-16905.2.B',
            'firmware-ec-R161-postsubmit',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-legacy-R160-16905.2.B',
            'firmware-brya-14505.B',
        ))

  def test_given_ec_zephyr_and_legacy_when_ranking_then_zephyr_outranks_legacy(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-legacy-R160-16905.2.B',
            'firmware-ec-R160-16905.2.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R160-16905.2.B',
            'firmware-ec-legacy-R160-16905.2.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-R160-16905.2.B',
            'firmware-ec-legacy-R161-16950.2.B',
        ))
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-ec-legacy-R161-postsubmit',
            'firmware-ec-R160-postsubmit',
        ))

  def test_given_ec_board_fallback_when_postsubmit_runs_then_upgrades(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'firmware-brya-14505.B',
            'firmware-ec-legacy-R161-postsubmit',
        ))

  def test_given_staging_prefix_when_ranking_then_matches_prod_precedence(
      self) -> None:
    self.assertTrue(
        update_gcs_pointers.should_update_pointer(
            'EC',
            'staging-firmware-ec-R159-16883.2.B',
            'staging-firmware-ec-R160-16905.2.B',
        ))
    self.assertFalse(
        update_gcs_pointers.should_update_pointer(
            'ANDROID',
            'staging-firmware-fatcat-16650.B',
            'staging-firmware-ap-R160-16905.2.B',
        ))


class GcsPointerClientTest(unittest.TestCase):

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_missing_object_when_applying_update_then_writes_no_cache(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_get.return_value = _make_response(404)
    mock_post.return_value = _make_response(200, '{}')

    payload = {
        'bucket':
            'firmware-image-archive',
        'updates': [{
            'kind': 'LATEST',
            'object_path': 'brya/firmware-brya-14505.B/LATEST',
            'value': ' 14505.966.0\n',
        }],
    }
    results = update_gcs_pointers.apply_updates(payload, 'fake-access-token')

    self.assertEqual(
        results,
        [
            update_gcs_pointers.PointerUpdateResult(
                object_path='brya/firmware-brya-14505.B/LATEST',
                status='updated',
                previous_value=None,
                candidate_value='14505.966.0',
            )
        ],
    )
    post_url = mock_post.call_args.args[1]
    self.assertIn('uploadType=multipart', post_url)
    self.assertIn('ifGenerationMatch=0', post_url)
    post_headers = mock_post.call_args.kwargs['headers']
    self.assertEqual(
        post_headers,
        {
            'Content-Type':
                'multipart/related; boundary=firmware_pointer_upload_boundary',
        },
    )
    raw_message = (f"Content-Type: {post_headers['Content-Type']}\r\n"
                   'MIME-Version: 1.0\r\n\r\n'
                  ).encode('utf-8') + mock_post.call_args.kwargs['data']
    message = email.message_from_bytes(raw_message)
    self.assertEqual(message.defects, [])
    parts = message.get_payload()
    self.assertEqual(len(parts), 2)
    metadata_part, media_part = parts
    self.assertEqual(metadata_part.defects, [])
    self.assertEqual(media_part.defects, [])
    self.assertEqual(
        metadata_part['Content-Type'],
        'application/json; charset=UTF-8',
    )
    metadata = json.loads(metadata_part.get_payload(decode=True))
    self.assertEqual(
        metadata,
        {
            'name': 'brya/firmware-brya-14505.B/LATEST',
            'contentType': 'text/plain; charset=utf-8',
            'cacheControl': 'no-cache, max-age=0',
        },
    )
    self.assertEqual(media_part['Content-Type'], 'text/plain; charset=utf-8')
    self.assertEqual(media_part.get_payload(decode=True), b'14505.966.0')

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_precondition_conflict_when_retrying_then_rechecks_and_skips(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_get.side_effect = [
        _make_response(200, '16905.2.6', {'X-Goog-Generation': '101'}),
        _make_response(200, '16905.2.8', {'X-Goog-Generation': '102'}),
    ]
    mock_post.return_value = _make_response(412, 'Precondition Failed')

    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    result = client.apply_update(
        update_gcs_pointers.PointerUpdate(
            kind='LATEST',
            object_path='fatcat/firmware-ec-R160-16905.2.B/LATEST',
            value='16905.2.7',
        ))

    self.assertEqual(
        result,
        update_gcs_pointers.PointerUpdateResult(
            object_path='fatcat/firmware-ec-R160-16905.2.B/LATEST',
            status='skipped',
            previous_value='16905.2.8',
            candidate_value='16905.2.7',
        ),
    )
    self.assertEqual(mock_get.call_count, 2)
    self.assertEqual(mock_post.call_count, 1)
    self.assertIn('ifGenerationMatch=101', mock_post.call_args.args[1])

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_repeated_412_when_exhausted_then_raises_runtime_error(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_get.return_value = _make_response(200, '16905.2.6',
                                           {'X-Goog-Generation': '101'})
    mock_post.return_value = _make_response(412, 'Precondition Failed')

    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    with self.assertRaises(RuntimeError):
      client.apply_update(
          update_gcs_pointers.PointerUpdate(
              kind='LATEST',
              object_path='fatcat/firmware-ec-R160-16905.2.B/LATEST',
              value='16905.2.7',
          ))

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_412_then_stale_value_when_retrying_then_writes_new_generation(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_get.side_effect = [
        _make_response(200, '16905.2.5', {'X-Goog-Generation': '101'}),
        _make_response(200, '16905.2.6', {'X-Goog-Generation': '102'}),
    ]
    mock_post.side_effect = [
        _make_response(412, 'Precondition Failed'),
        _make_response(200, '{}'),
    ]

    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    result = client.apply_update(
        update_gcs_pointers.PointerUpdate(
            kind='LATEST',
            object_path='fatcat/firmware-ec-R160-16905.2.B/LATEST',
            value='16905.2.7',
        ))

    self.assertEqual(
        result,
        update_gcs_pointers.PointerUpdateResult(
            object_path='fatcat/firmware-ec-R160-16905.2.B/LATEST',
            status='updated',
            previous_value='16905.2.6',
            candidate_value='16905.2.7',
        ),
    )
    self.assertEqual(mock_post.call_count, 2)
    self.assertIn('ifGenerationMatch=102', mock_post.call_args.args[1])
    self.assertIn(
        'fatcat%2Ffirmware-ec-R160-16905.2.B%2FLATEST',
        mock_get.call_args.args[1],
    )

  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_missing_generation_or_http_error_when_reading_then_raises(
      self,
      mock_get: mock.MagicMock,
  ) -> None:
    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    mock_get.return_value = _make_response(200, '16905.2.6')
    with self.assertRaises(RuntimeError):
      client.read_object('fatcat/firmware-ec-R160-16905.2.B/LATEST')

    mock_get.return_value = _make_response(403, 'Forbidden')
    with self.assertRaises(RuntimeError):
      client.read_object('fatcat/firmware-ec-R160-16905.2.B/LATEST')

  @mock.patch.object(requests.Session, 'post', autospec=True)
  def test_given_http_error_when_writing_object_then_raises(
      self,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_post.return_value = _make_response(403, 'Forbidden')
    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    with self.assertRaises(RuntimeError):
      client.write_object(
          'fatcat/firmware-ec-R160-16905.2.B/LATEST',
          '16905.2.7',
          '101',
      )

  @mock.patch.object(futures, 'as_completed', autospec=True)
  @mock.patch.object(futures, 'ThreadPoolExecutor', autospec=True)
  @mock.patch.object(update_gcs_pointers, 'GcsPointerClient', autospec=True)
  def test_given_base_exception_when_applying_then_shuts_down_before_close(
      self,
      mock_client_class: mock.MagicMock,
      mock_executor_class: mock.MagicMock,
      mock_as_completed: mock.MagicMock,
  ) -> None:
    mock_client = mock_client_class.return_value
    mock_executor = mock_executor_class.return_value
    mock_as_completed.side_effect = KeyboardInterrupt()
    call_order = mock.Mock()
    call_order.attach_mock(mock_executor.shutdown, 'shutdown')
    call_order.attach_mock(mock_client.close, 'close')

    with self.assertRaises(KeyboardInterrupt):
      update_gcs_pointers.apply_updates(
          {
              'bucket':
                  'firmware-image-archive',
              'updates': [{
                  'kind': 'LATEST',
                  'object_path': 'fatcat/firmware-ec-R160-16905.2.B/LATEST',
                  'value': '16905.2.7',
              }],
          },
          'fake-access-token',
      )

    self.assertEqual(
        call_order.mock_calls,
        [
            mock.call.shutdown(wait=True, cancel_futures=True),
            mock.call.close(),
        ],
    )

  def test_given_empty_updates_when_applying_then_returns_empty_results(
      self) -> None:
    results = update_gcs_pointers.apply_updates(
        {
            'bucket': 'firmware-image-archive',
            'updates': []
        },
        'fake-access-token',
    )
    self.assertEqual(results, [])

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_unrecognized_builder_in_batch_when_applying_then_no_gcs_calls(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    payload = {
        'bucket':
            'firmware-image-archive',
        'updates': [
            {
                'kind': 'LATEST',
                'object_path': 'brya/firmware-brya-14505.B/LATEST',
                'value': '14505.966.0',
            },
            {
                'kind': 'AP',
                'object_path': 'brya/AP-BUILDER-omnigul',
                'value': 'firmware-ap-postsubmit',
            },
        ],
    }

    with self.assertRaises(ValueError):
      update_gcs_pointers.apply_updates(payload, 'fake-access-token')

    mock_get.assert_not_called()
    mock_post.assert_not_called()

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_invalid_utf8_in_gcs_when_applying_then_replaces_and_repairs(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    mock_get.return_value = _make_response(
        200,
        b'\xff\xfeinvalid\n',
        {'X-Goog-Generation': '77'},
    )
    mock_post.return_value = _make_response(200, '{}')

    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    result = client.apply_update(
        update_gcs_pointers.PointerUpdate(
            kind='LATEST',
            object_path='brya/firmware-brya-14505.B/LATEST',
            value='14505.966.0',
        ))

    self.assertEqual(result.status, 'updated')
    self.assertEqual(result.previous_value, '\ufffd\ufffdinvalid')
    self.assertEqual(result.candidate_value, '14505.966.0')
    self.assertIn('ifGenerationMatch=77', mock_post.call_args.args[1])

  def test_given_mixed_results_when_formatting_logs_then_logs_transitions(
      self) -> None:
    results = [
        update_gcs_pointers.PointerUpdateResult(
            object_path='rex/EC-BUILDER-karis',
            status='skipped',
            previous_value='firmware-ec-R160-16905.2.B',
            candidate_value='firmware-ec-R161-postsubmit',
        ),
        update_gcs_pointers.PointerUpdateResult(
            object_path='brox/EC-BUILDER-brox',
            status='skipped',
            previous_value='firmware-ec-R160-16905.2.B',
            candidate_value='firmware-ec-R160-16905.2.B',
        ),
        update_gcs_pointers.PointerUpdateResult(
            object_path='atria/firmware-ap-R160-16905.2.B/LATEST',
            status='updated',
            previous_value=None,
            candidate_value='16905.2.7',
        ),
        update_gcs_pointers.PointerUpdateResult(
            object_path='brox/firmware-ec-R160-16905.2.B/LATEST',
            status='updated',
            previous_value='16905.2.6',
            candidate_value='16905.2.7',
        ),
    ]

    log_lines = update_gcs_pointers.format_update_logs(results)

    self.assertEqual(
        log_lines,
        [
            'UPDATED atria/firmware-ap-R160-16905.2.B/LATEST: '
            '<missing> -> 16905.2.7',
            'UPDATED brox/firmware-ec-R160-16905.2.B/LATEST: '
            '16905.2.6 -> 16905.2.7',
            'SKIPPED rex/EC-BUILDER-karis: kept firmware-ec-R160-16905.2.B '
            'over firmware-ec-R161-postsubmit',
            'Updated 2 pointer(s), skipped 2.',
        ],
    )

  def test_given_empty_or_multiline_previous_when_formatting_then_sanitizes(
      self) -> None:
    results = [
        update_gcs_pointers.PointerUpdateResult(
            object_path='atria/firmware-ap-R160-16905.2.B/LATEST',
            status='updated',
            previous_value='',
            candidate_value='16905.2.7',
        ),
        update_gcs_pointers.PointerUpdateResult(
            object_path='brox/firmware-ec-R160-16905.2.B/LATEST',
            status='updated',
            previous_value='bad\nline',
            candidate_value='16905.2.7',
        ),
    ]

    log_lines = update_gcs_pointers.format_update_logs(results)

    self.assertEqual(
        log_lines,
        [
            'UPDATED atria/firmware-ap-R160-16905.2.B/LATEST: '
            '<empty> -> 16905.2.7',
            "UPDATED brox/firmware-ec-R160-16905.2.B/LATEST: "
            "'bad\\nline' -> 16905.2.7",
            'Updated 2 pointer(s), skipped 0.',
        ],
    )

  def test_given_latest_and_builders_when_applying_then_writes_latest_first(
      self) -> None:
    fake_client = _RecordingPointerClient()
    payload = {
        'bucket':
            'firmware-image-archive',
        'updates': [
            {
                'kind': 'EC',
                'object_path': 'brox/EC-BUILDER-brox',
                'value': 'firmware-ec-R160-16905.2.B',
            },
            {
                'kind': 'LATEST',
                'object_path': 'brox/firmware-ec-R160-16905.2.B/LATEST',
                'value': '16905.2.7',
            },
            {
                'kind': 'EC',
                'object_path': 'rex/EC-BUILDER-karis',
                'value': 'firmware-ec-R160-16905.2.B',
            },
            {
                'kind': 'LATEST',
                'object_path': 'rex/firmware-ec-R160-16905.2.B/LATEST',
                'value': '16905.2.7',
            },
        ],
    }

    results = update_gcs_pointers.apply_updates(payload, 'fake-access-token',
                                                client=fake_client)

    self.assertEqual(len(results), 4)
    latest_ends = [
        index for index, (event, path) in enumerate(fake_client.events)
        if event == 'end' and path.endswith('/LATEST')
    ]
    builder_starts = [
        index for index, (event, path) in enumerate(fake_client.events)
        if event == 'start' and 'BUILDER' in path
    ]
    self.assertLess(max(latest_ends), min(builder_starts))

  def test_given_latest_failure_when_applying_then_skips_builder_updates(
      self) -> None:
    fake_client = _RecordingPointerClient(
        fail_object_path='brox/firmware-ec-R160-16905.2.B/LATEST')
    payload = {
        'bucket':
            'firmware-image-archive',
        'updates': [
            {
                'kind': 'LATEST',
                'object_path': 'brox/firmware-ec-R160-16905.2.B/LATEST',
                'value': '16905.2.7',
            },
            {
                'kind': 'EC',
                'object_path': 'brox/EC-BUILDER-brox',
                'value': 'firmware-ec-R160-16905.2.B',
            },
        ],
    }

    with self.assertRaises(RuntimeError):
      update_gcs_pointers.apply_updates(payload, 'fake-access-token',
                                        client=fake_client)

    self.assertFalse(any('BUILDER' in path for _, path in fake_client.events))

  @mock.patch.object(requests.Session, 'post', autospec=True)
  @mock.patch.object(requests.Session, 'get', autospec=True)
  def test_given_invalid_bucket_or_path_when_applying_then_no_gcs_calls(
      self,
      mock_get: mock.MagicMock,
      mock_post: mock.MagicMock,
  ) -> None:
    invalid_payloads = (
        {
            'bucket': None,
            'updates': [],
        },
        {
            'bucket': 'bad/bucket',
            'updates': [],
        },
        {
            'bucket':
                'firmware-image-archive',
            'updates': [{
                'kind': 'LATEST',
                'object_path': 'brya//LATEST',
                'value': '14505.966.0',
            }],
        },
        {
            'bucket':
                'firmware-image-archive',
            'updates': [{
                'kind': 'LATEST',
                'object_path': '/brya/firmware-brya-14505.B/LATEST',
                'value': '14505.966.0',
            }],
        },
        {
            'bucket':
                'firmware-image-archive',
            'updates': [{
                'kind': 'LATEST',
                'object_path': 'brya/../LATEST',
                'value': '14505.966.0',
            }],
        },
        {
            'bucket':
                'firmware-image-archive',
            'updates': [{
                'kind': 'LATEST',
                'object_path': None,
                'value': '14505.966.0',
            }],
        },
    )
    for payload in invalid_payloads:
      with self.subTest(payload=payload):
        with self.assertRaises(ValueError):
          update_gcs_pointers.apply_updates(payload, 'fake-access-token')

    mock_get.assert_not_called()
    mock_post.assert_not_called()

  def test_given_closed_client_when_requesting_session_then_creates_new_session(
      self) -> None:
    client = update_gcs_pointers.GcsPointerClient('firmware-image-archive',
                                                  'fake-access-token')
    first_session = client._session()  # pylint: disable=protected-access
    adapter = first_session.get_adapter('https://storage.googleapis.com')
    self.assertEqual(adapter.max_retries.total, 4)
    self.assertEqual(adapter.max_retries.allowed_methods, ['GET', 'POST'])
    client.close()
    second_session = client._session()  # pylint: disable=protected-access
    self.assertIsNot(first_session, second_session)
    client.close()

  @mock.patch.object(update_gcs_pointers, 'apply_updates', autospec=True)
  def test_given_cli_args_when_running_main_then_prints_update_logs(
      self,
      mock_apply_updates: mock.MagicMock,
  ) -> None:
    mock_apply_updates.return_value = [
        update_gcs_pointers.PointerUpdateResult(
            object_path='brya/firmware-brya-14505.B/LATEST',
            status='updated',
            previous_value=None,
            candidate_value='14505.966.0',
        ),
    ]
    payload = {
        'bucket':
            'firmware-image-archive',
        'updates': [{
            'kind': 'LATEST',
            'object_path': 'brya/firmware-brya-14505.B/LATEST',
            'value': '14505.966.0',
        }],
    }
    with tempfile.TemporaryDirectory() as temp_dir:
      temp_path = Path(temp_dir)
      token_file = temp_path / 'token.txt'
      input_file = temp_path / 'input.json'
      token_file.write_text('  secret-token\n', encoding='utf-8')
      input_file.write_text(json.dumps(payload), encoding='utf-8')
      stdout = io.StringIO()
      with contextlib.redirect_stdout(stdout):
        exit_code = update_gcs_pointers.main([
            '--token-file',
            str(token_file),
            '--input-json',
            str(input_file),
        ])

    self.assertEqual(exit_code, 0)
    mock_apply_updates.assert_called_once_with(payload, 'secret-token')
    self.assertEqual(
        stdout.getvalue().splitlines(),
        [
            'UPDATED brya/firmware-brya-14505.B/LATEST: '
            '<missing> -> 14505.966.0',
            'Updated 1 pointer(s), skipped 0.',
        ],
    )


if __name__ == '__main__':
  unittest.main()
