# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests find_attested_sbom and download_verified_sbom."""

import json

from recipe_engine import post_process

from RECIPE_MODULES.chromeos.cros_ssci.api import (
    LocalSBOM,
    UploadedSBOM,
    _REFERENCE_PREDICATE_V01,
    _SPDX_MIME_TYPE,
)

DEPS = [
    'cros_ssci',
    'recipe_engine/assertions',
    'recipe_engine/file',
    'recipe_engine/path',
    'recipe_engine/properties',
]

_IMAGE_SHA256 = 'cc367919f9c6336c410526c6c022ab0294a5c7d64f3193bfa1f668c999c3a2d6'
_OTHER_IMAGE_SHA256 = '2e2296521e8c3a8f4bd2a9a0b6c1ad1f0f4f8b9d3e7c5a6b1d2e3f4a5b6c7d8e'
_IMAGE_GS_URL = ('gs://chromeos-releases/stable-channel/jacuzzi/16868.36.0/'
                 'chromeos_16868.36.0_jacuzzi_recovery_stable-channel_mp.bin')
_SBOM = UploadedSBOM(
    digest='efe2d5a849c5f3c1491576a0cf7d277ef3e9e7df2e312500c598da781328e341',
    gs_url=f'{_IMAGE_GS_URL}.spdx.json',
)
_OTHER_SBOM = UploadedSBOM(
    digest='0c400d68f1b1c4e2a3d5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7',
    gs_url=f'{_IMAGE_GS_URL}.other.spdx.json',
)


def RunSteps(api):
  sbom = api.cros_ssci.find_attested_sbom(
      api.path.cleanup_dir / 'image.bin.intoto.jsonl',
      _IMAGE_SHA256,
      expected_gs_bucket='chromeos-releases',
  )
  if not api.properties.get('expect_sbom'):
    api.assertions.assertIsNone(sbom)
    return

  api.assertions.assertEqual(sbom, _SBOM)
  local_sbom = api.cros_ssci.download_verified_sbom(sbom)
  if not api.properties.get('expect_verified', True):
    api.assertions.assertIsNone(local_sbom)
    return

  api.assertions.assertEqual(
      local_sbom,
      LocalSBOM(
          path=api.path.cleanup_dir / 'cros_ssci__tmp_1/target.spdx.json',
          digest=_SBOM.digest,
      ),
  )
  uploaded = api.cros_ssci.upload_sbom(
      local_sbom.path,
      gs_bucket='chromeos-releases',
      gs_path='payload.bin.spdx.json',
      digest=local_sbom.digest,
  )
  api.assertions.assertEqual(
      uploaded,
      UploadedSBOM(
          digest=_SBOM.digest,
          gs_url='gs://chromeos-releases/payload.bin.spdx.json',
      ),
  )


def GenTests(api):
  read_step = 'find attested SBOM.read attestation bundle'
  make_bundle = api.cros_ssci.image_attestation_bundle

  def ref(
      subject_sha256=_IMAGE_SHA256,
      location=_OTHER_SBOM.gs_url,
      digest=_OTHER_SBOM.digest,
      mime_type=_SPDX_MIME_TYPE,
      extra_subjects=None,
  ):
    return api.cros_ssci.attestation(
        subject_sha256,
        _REFERENCE_PREDICATE_V01,
        {
            'location': location,
            'mimeType': mime_type,
            'digest': {
                'sha256': digest
            },
        },
        extra_subjects=extra_subjects,
    )

  # Exercises blank lines, non-in-toto envelopes, provenance skipping, wrong
  # subject, non-SPDX, non-GCS, empty digest, multi-subject match, and dedup.
  mixed_bundle = '\n'.join([
      '',
      json.dumps({
          'payloadType': 'text/plain',
          'payload': 'not-json'
      }),
      make_bundle(_IMAGE_SHA256).strip(),
      ref(subject_sha256=_OTHER_IMAGE_SHA256),
      ref(mime_type='text/plain'),
      ref(location='/tmp/baseline-sbom.spdx.json'),
      ref(digest=''),
      ref(
          location=_SBOM.gs_url,
          digest=_SBOM.digest,
          extra_subjects=[{
              'name': 'other',
              'digest': {
                  'sha512': 'ab' * 64
              }
          }],
      ),
      '',
      ref(location=_OTHER_SBOM.gs_url, digest=_SBOM.digest),
  ])

  yield api.test(
      'found',
      api.properties(expect_sbom=True),
      api.step_data(read_step, api.file.read_text(mixed_bundle)),
      api.post_check(post_process.StepTextEquals, 'find attested SBOM',
                     f'{_SBOM.gs_url} ({_SBOM.digest})'),
      api.post_check(
          post_process.StepCommandContains,
          'download and verify SBOM.gsutil download SBOM',
          ['cp', _SBOM.gs_url, '[CLEANUP]/cros_ssci__tmp_1/target.spdx.json']),
      api.post_check(post_process.StepCommandContains, 'gsutil upload', [
          'cp', '[CLEANUP]/cros_ssci__tmp_1/target.spdx.json',
          'gs://chromeos-releases/payload.bin.spdx.json'
      ]),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'digest-mismatch',
      api.properties(expect_sbom=True, expect_verified=False),
      api.step_data(read_step,
                    api.file.read_text(make_bundle(_IMAGE_SHA256, _SBOM))),
      api.step_data('download and verify SBOM.Compute file hash',
                    api.file.file_hash(_OTHER_SBOM.digest)),
      api.post_check(
          post_process.StepTextEquals, 'download and verify SBOM',
          f'digest mismatch: got {_OTHER_SBOM.digest}, expected {_SBOM.digest}'
      ),
      api.post_process(post_process.DropExpectation),
  )

  for name, bad_url in [
      ('wrong-bucket', 'gs://chromeos-releases-test/target.spdx.json'),
      ('bad-url', 'gs://chromeos-releases/*/target.spdx.json#123'),
  ]:
    yield api.test(
        f'rejects-{name}',
        api.step_data(
            read_step,
            api.file.read_text(
                make_bundle(
                    _IMAGE_SHA256,
                    UploadedSBOM(digest=_SBOM.digest, gs_url=bad_url),
                ))),
        api.post_check(post_process.StepTextEquals, 'find attested SBOM',
                       f'ignoring unexpected SBOM location: {bad_url}'),
        api.post_process(post_process.DropExpectation),
    )

  yield api.test(
      'none',
      api.step_data(read_step, api.file.read_text(make_bundle(_IMAGE_SHA256))),
      api.post_check(post_process.StepTextEquals, 'find attested SBOM',
                     'found 0 SBOMs, expected 1'),
      api.post_process(post_process.DropExpectation),
  )
