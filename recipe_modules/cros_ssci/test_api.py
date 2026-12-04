# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Test API for the cros_ssci module."""

import base64
import json
from typing import Optional

from recipe_engine import recipe_test_api

from RECIPE_MODULES.chromeos.cros_ssci.api import (
    UploadedSBOM,
    _IN_TOTO_PAYLOAD_TYPE,
    _REFERENCE_PREDICATE_V01,
    _SPDX_MIME_TYPE,
)

_BUILDER_ID = 'https://chromium.googlesource.com/builders/luci'
_IN_TOTO_STATEMENT_V1 = 'https://in-toto.io/Statement/v1'
_SLSA_PROVENANCE_V02 = 'https://slsa.dev/provenance/v0.2'


class CrosSsciTestApi(recipe_test_api.RecipeTestApi):
  """Test helpers for the cros_ssci module."""

  def attestation(
      self,
      artifact_sha256: str,
      predicate_type: str,
      predicate: dict,
      extra_subjects: Optional[list[dict]] = None,
  ) -> str:
    """Build a single DSSE envelope line for an in-toto JSONL bundle."""
    subjects = list(extra_subjects or [])
    subjects.append({
        'name': '_',
        'digest': {
            'sha256': artifact_sha256
        },
    })
    statement = {
        '_type': _IN_TOTO_STATEMENT_V1,
        'subject': subjects,
        'predicateType': predicate_type,
        'predicate': predicate,
    }
    return json.dumps({
        'payloadType': _IN_TOTO_PAYLOAD_TYPE,
        'payload': base64.b64encode(json.dumps(statement).encode()).decode(),
        'signatures': [{
            'sig': 'c2lnbmF0dXJl'
        }],
    })

  def image_attestation_bundle(self, image_sha256: str,
                               sbom: Optional[UploadedSBOM] = None) -> str:
    """Build an image in-toto JSONL bundle with provenance and optional SBOM."""
    lines = [
        self.attestation(image_sha256, _SLSA_PROVENANCE_V02,
                         {'builder': {
                             'id': _BUILDER_ID
                         }})
    ]
    if sbom:
      lines.append(
          self.attestation(
              image_sha256, _REFERENCE_PREDICATE_V01, {
                  'digest': {
                      'sha256': sbom.digest
                  },
                  'location': sbom.gs_url,
                  'mimeType': _SPDX_MIME_TYPE,
                  'referrerId': _BUILDER_ID,
              }))
    return ''.join(f'{line}\n' for line in lines)
