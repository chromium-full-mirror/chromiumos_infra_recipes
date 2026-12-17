# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Publishes GCS firmware LATEST and per-target builder pointer files."""

from collections.abc import Iterable, Mapping, Sequence
import re
from typing import Any

from PB.recipe_modules.chromeos.firmware_pointers.firmware_pointers import (
    FirmwarePointersProperties,)
from recipe_engine import recipe_api

# OAuth scope needed to read and overwrite pointer files in GCS.
_STORAGE_SCOPE = 'https://www.googleapis.com/auth/devstorage.read_write'

# Cap step duration well below typical build timeouts while allowing retries
# when updating hundreds of targets across ~35 boards.
_STEP_TIMEOUT_SECONDS = 10 * 60

# Matches per-target EC/ISH/FPMCU image tarballs such as
# "brox.EC.tar.bz2" or "ruby-ish.EC.16905.2.7.tar.bz2", excluding ".EC_elf.".
_EC_TARBALL_RE = re.compile(
    r'^(?P<target>[A-Za-z0-9][A-Za-z0-9_-]*)'
    r'\.EC(?:\.\d+(?:\.\d+)*)?\.tar\.bz2$',
    re.ASCII,
)

# Matches per-target AP image tarballs such as "grogu.1234.56.0.tar.bz2",
# excluding board-level archives like "atria/firmware_from_source.tar.bz2".
_AP_TARBALL_RE = re.compile(
    r'^(?P<target>[A-Za-z0-9][A-Za-z0-9_-]*)\.\d+(?:\.\d+)*\.tar\.bz2$',
    re.ASCII,
)

_POINTER_KINDS = ('AP', 'ANDROID', 'EC')


class FirmwarePointersApi(recipe_api.RecipeApi):
  """API for updating GCS LATEST and per-target firmware builder pointers."""

  def __init__(
      self,
      properties: FirmwarePointersProperties,
      *args: Any,
      **kwargs: Any,
  ) -> None:
    """Initializes the instance."""
    super().__init__(*args, **kwargs)
    self._properties = properties

  @staticmethod
  def extract_targets_from_tarballs(
      tarball_names: Iterable[str],
      *,
      avb_enabled: bool,
      include_ec: bool = True,
  ) -> dict[str, list[str]]:
    """Classifies per-device firmware tarballs by pointer kind.

    Args:
      tarball_names: Relative or base filenames of published firmware tarballs.
      avb_enabled: Whether AP tarballs carry Android Verified Boot (AVB) images.
      include_ec: Whether to include EC tarballs. Set to False for AVB branches
        that bundle stale copies of legacy EC images.

    Returns:
      Mapping from pointer kind ('AP', 'ANDROID', 'EC') to sorted unique device
      target names, or `{}` when no per-device firmware tarballs match.
    """
    targets_by_kind: dict[str, set[str]] = {}
    for kind in _POINTER_KINDS:
      targets_by_kind[kind] = set()
    ap_kind = 'ANDROID' if avb_enabled else 'AP'
    for tarball_name in tarball_names:
      ec_match = _EC_TARBALL_RE.fullmatch(tarball_name)
      if ec_match:
        if include_ec:
          targets_by_kind['EC'].add(ec_match.group('target'))
        continue
      ap_match = _AP_TARBALL_RE.fullmatch(tarball_name)
      if ap_match:
        targets_by_kind[ap_kind].add(ap_match.group('target'))
    return {
        kind: sorted(targets)
        for kind, targets in targets_by_kind.items()
        if targets
    }

  def _filter_targets(self, targets: Sequence[str]) -> list[str]:
    """Applies configured include/exclude filters to target names.

    Args:
      targets: Device target names discovered from published tarballs.

    Returns:
      Sorted unique target names eligible for *-BUILDER-<target> updates, or
      `[]` when no targets pass the configured filters.
    """
    include_targets = frozenset(self._properties.include_targets)
    exclude_targets = frozenset(self._properties.exclude_targets)
    filtered: list[str] = []
    for target in sorted(set(targets)):
      if not target:
        continue
      if include_targets and target not in include_targets:
        continue
      if target in exclude_targets:
        continue
      filtered.append(target)
    return filtered

  @staticmethod
  def _has_pointer_targets(
      targets_by_kind: Mapping[str, Sequence[str]],
  ) -> bool:
    """Returns whether `targets_by_kind` contains any non-empty pointer target.

    Args:
      targets_by_kind: Mapping from pointer kind to target names.

    Returns:
      True if any supported pointer kind has at least one non-empty target name.
    """
    for pointer_kind in _POINTER_KINDS:
      if any(targets_by_kind.get(pointer_kind, ())):
        return True
    return False

  def publish(
      self,
      bucket: str,
      builder_name: str,
      platform_version: str,
      targets_by_board: Mapping[str, Mapping[str, Sequence[str]]],
  ) -> None:
    """Updates GCS LATEST and optional per-target builder pointer files.

    Updates `<board>/<builder_name>/LATEST` to `platform_version` for every
    board in `targets_by_board` that has at least one per-device firmware
    target (monotonically). When `publish_builder_pointers` is enabled via
    module properties, also updates `<board>/{AP,ANDROID,EC}-BUILDER-<target>`
    pointers subject to branch precedence and include/exclude filters.

    Args:
      bucket: GCS bucket name without the `gs://` prefix.
      builder_name: Published builder directory name (without `-branch`).
      platform_version: Dotted ChromeOS platform version (e.g. `16905.2.7`).
      targets_by_board: Mapping of board name to a mapping of pointer kind
        (`AP`, `ANDROID`, `EC`) to device target names.
    """
    if not bucket or not builder_name or not platform_version:
      return
    boards = sorted(
        board for board, targets_by_kind in targets_by_board.items()
        if board and self._has_pointer_targets(targets_by_kind))
    if not boards:
      return

    updates: list[dict[str, str]] = []
    for board in boards:
      updates.append({
          'kind': 'LATEST',
          'object_path': f'{board}/{builder_name}/LATEST',
          'value': platform_version,
      })
      if not self._properties.publish_builder_pointers:
        continue
      targets_by_kind = targets_by_board[board]
      for pointer_kind in _POINTER_KINDS:
        for target in self._filter_targets(
            targets_by_kind.get(pointer_kind, ())):
          updates.append({
              'kind': pointer_kind,
              'object_path': f'{board}/{pointer_kind}-BUILDER-{target}',
              'value': builder_name,
          })

    payload = {'bucket': bucket, 'updates': updates}
    with self.m.step.nest('publish firmware pointers') as presentation:
      presentation.logs['input'] = self.m.json.dumps(payload, indent=2,
                                                     sort_keys=True)
      access_token = self.m.service_account.default().get_access_token(
          [_STORAGE_SCOPE])
      self.m.step(
          'update pointers',
          [
              self.resource('update_gcs_pointers.py'),
              '--token-file',
              self.m.raw_io.input_text(access_token),
              '--input-json',
              self.m.json.input(payload),
          ],
          timeout=_STEP_TIMEOUT_SECONDS,
      )
