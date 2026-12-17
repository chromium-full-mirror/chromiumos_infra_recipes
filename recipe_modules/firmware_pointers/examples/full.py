# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for the firmware_pointers recipe module."""

from recipe_engine import post_process

DEPS = [
    'recipe_engine/properties',
    'firmware_pointers',
]


def RunSteps(api):
  tarball_names = api.properties.get(
      'tarball_names',
      [
          'omnigul.14505.966.0.tar.bz2',
          'omnigul.EC.14505.966.0.tar.bz2',
          'omnigul.EC_elf.14505.966.0.tar.bz2',
          'brya/firmware_from_source.tar.bz2',
      ],
  )
  targets_by_kind = api.firmware_pointers.extract_targets_from_tarballs(
      tarball_names,
      avb_enabled=api.properties.get('avb_enabled', False),
      include_ec=api.properties.get('include_ec', True),
  )
  board_name = api.properties.get('board_name', 'brya')
  targets_by_board = api.properties.get('targets_by_board')
  if targets_by_board is None:
    targets_by_board = {board_name: targets_by_kind} if tarball_names else {}
  api.firmware_pointers.publish(
      api.properties.get('bucket', 'firmware-image-archive'),
      api.properties.get('builder_name', 'firmware-brya-14505.B'),
      api.properties.get('platform_version', '14505.966.0'),
      targets_by_board,
  )


def GenTests(api):
  yield api.test(
      'latest-only',
      api.post_check(post_process.MustRun,
                     'publish firmware pointers.update pointers'),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"bucket": "firmware-image-archive"',
              '"object_path": "brya/firmware-brya-14505.B/LATEST"',
              '"value": "14505.966.0"',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['AP-BUILDER', 'EC-BUILDER', 'ANDROID-BUILDER'],
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'builder-pointers-filtered',
      api.properties(
          board_name='jacuzzi',
          tarball_names=[
              'cozmo.12574.314.0.tar.bz2',
              'pico.12574.314.0.tar.bz2',
              'burnet.12574.314.0.tar.bz2',
          ],
          builder_name='firmware-icarus-12574.B',
          **{
              '$chromeos/firmware_pointers': {
                  'publish_builder_pointers': True,
                  'include_targets': ['cozmo', 'pico'],
                  'exclude_targets': ['cozmo'],
              },
          },
      ),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          ['"object_path": "jacuzzi/AP-BUILDER-pico"'],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['AP-BUILDER-cozmo', 'AP-BUILDER-burnet'],
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'android-avb-no-ec',
      api.properties(
          avb_enabled=True,
          include_ec=False,
          builder_name='firmware-android-brya-14505.885.B',
          **{
              '$chromeos/firmware_pointers': {
                  'publish_builder_pointers': True,
              },
          },
      ),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          ['"object_path": "brya/ANDROID-BUILDER-omnigul"'],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['EC-BUILDER', 'AP-BUILDER'],
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty-noop',
      api.properties(tarball_names=[]),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty-version-noop',
      api.properties(platform_version=''),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty-board-noop',
      api.properties(board_name=''),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty-builder-noop',
      api.properties(builder_name=''),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'no-per-device-tarballs-noop',
      api.properties(
          tarball_names=[
              'brya/firmware_from_source.tar.bz2',
              'brya/ebuild_logs.tar.xz',
          ],
      ),
      api.post_check(post_process.DoesNotRun, 'publish firmware pointers'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'empty-target-and-unknown-kind-filtered',
      api.properties(
          targets_by_board={
              'brya': {
                  'AP': ['', 'omnigul'],
              },
              'nissa': {
                  'AP': [''],
                  'OTHER': ['foo'],
              },
          },
          **{
              '$chromeos/firmware_pointers': {
                  'publish_builder_pointers': True,
              },
          },
      ),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "brya/firmware-brya-14505.B/LATEST"',
              '"object_path": "brya/AP-BUILDER-omnigul"',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['AP-BUILDER-"', 'nissa'],
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      'special-target-names-and-exclusions',
      api.properties(
          tarball_names=[
              'ruby-ish.EC.16905.2.7.tar.bz2',
              'adl_ish_lite.EC.15236.0.0.tar.bz2',
              'pujjo1e.15217.1001.0.tar.bz2',
              'ChromeOS-firmware-R160.tar.bz2',
              'brox.EC.signed.tar.bz2',
              'tokens.bin',
          ],
          **{
              '$chromeos/firmware_pointers': {
                  'publish_builder_pointers': True,
              },
          },
      ),
      api.post_check(
          post_process.LogContains,
          'publish firmware pointers',
          'input',
          [
              '"object_path": "brya/EC-BUILDER-ruby-ish"',
              '"object_path": "brya/EC-BUILDER-adl_ish_lite"',
              '"object_path": "brya/AP-BUILDER-pujjo1e"',
          ],
      ),
      api.post_check(
          post_process.LogDoesNotContain,
          'publish firmware pointers',
          'input',
          ['ChromeOS-firmware', 'brox', 'tokens'],
      ),
      api.post_process(post_process.DropExpectation),
  )
