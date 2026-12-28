# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Deps for the cft_container_cache recipe module."""

from .api import CftContainerCacheApi as API

DEPS = [
    'recipe_engine/buildbucket',
    'recipe_engine/file',
    'recipe_engine/led',
    'recipe_engine/path',
    'recipe_engine/raw_io',
    'recipe_engine/step',
    'recipe_engine/time',
    'recipe_engine/uuid',
    'depot_tools/gsutil',
    'cros_infra_config',
    'cros_tags',
    'cros_version',
    'easy',
]
