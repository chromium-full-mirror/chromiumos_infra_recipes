# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Publishes GCS firmware LATEST and per-target builder pointer files."""

from PB.recipe_modules.chromeos.firmware_pointers.firmware_pointers import (
    FirmwarePointersProperties,)

from .api import FirmwarePointersApi as API

DEPS = [
    'recipe_engine/json',
    'recipe_engine/raw_io',
    'recipe_engine/service_account',
    'recipe_engine/step',
]

PROPERTIES = FirmwarePointersProperties
