# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Tests for keyset finalization artifact helpers in keyset_utils."""

from recipe_engine import post_process
from recipe_engine import recipe_api
from recipe_engine import recipe_test_api

DEPS = [
    "recipe_engine/assertions",
    "recipe_engine/file",
    "recipe_engine/path",
    "recipe_engine/properties",
    "keyset_utils",
]


def RunSteps(api: recipe_api.RecipeApi):
  work_dir = api.path.start_dir / "work"
  release_keys_path = api.path.start_dir / "release-keys"
  keyset_name = api.properties.get("keyset_name", "FooPreMPKeys")
  work_keyset_dir = api.keyset_utils.populate_keyset_work_dir(
      work_dir=work_dir,
      keyset_name=keyset_name,
      inbox_artifacts=api.properties.get("inbox_artifacts", []),
      release_keys_path=release_keys_path,
      kms_keyring=api.properties.get(
          "kms_keyring",
          "projects/example/locations/us/keyRings/{keyset_name}",
      ),
      is_staging=api.properties.get("is_staging", False),
      dry_run=api.properties.get("dry_run", False),
  )
  api.assertions.assertEqual(work_keyset_dir, work_dir / keyset_name)

  api.keyset_utils.copy_finalized_keys(
      work_keyset_dir=work_keyset_dir,
      release_keys_path=release_keys_path,
      keyset_name=keyset_name,
      patterns=api.properties.get(
          "patterns",
          [
              "firmware_*.vbpubk",
              "key_*.vbpubk",
              "*.keyblock",
              "subdir/*.yaml",
          ],
      ),
  )


def GenTests(api: recipe_test_api.RecipeTestApi):
  yield api.test(
      "basic",
      api.properties(
          inbox_artifacts=["sub/inbox1", "inbox2", "firmware_key.vbpubk"],
      ),
      api.step_data(
          "copy finalized keys to release-keys.list finalized keyset artifacts",
          api.file.listdir([
              "firmware.keyblock",
              "firmware_key.vbpubk",
              "key_pub.vbpubk",
              "other.txt",
              "pkcs11-config.yaml",
              "subdir/ignored.txt",
              "subdir/included.yaml",
              "subdir/other_included.yaml",
          ]),
      ),
      api.post_check(
          post_process.StepCommandContains,
          "populate keyset work dir.copy sub/inbox1",
          [
              "[START_DIR]/work/inbox/sub/inbox1",
              "[START_DIR]/work/FooPreMPKeys/inbox1",
          ],
      ),
      api.post_check(
          post_process.MustRun,
          "populate keyset work dir.copy firmware_key.vbpubk",
      ),
      api.post_check(
          post_process.MustRun,
          "populate keyset work dir.write pkcs11-config.yaml",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy firmware.keyblock",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy firmware_key.vbpubk",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy key_pub.vbpubk",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.ensure release-keys dir subdir",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "copy finalized keys to release-keys."
          "ensure release-keys dir subdir (2)",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy subdir/included.yaml",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy subdir/other_included.yaml",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "copy finalized keys to release-keys.copy subdir/ignored.txt",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "copy finalized keys to release-keys.copy other.txt",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "copy finalized keys to release-keys.copy pkcs11-config.yaml",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "staging-dry-run",
      api.properties(
          is_staging=True,
          dry_run=True,
          inbox_artifacts=[
              "firmware_key.vbpubk",
              "sub/kernel_subkey.vbpubk",
          ],
          kms_keyring="projects/example-staging/locations/us/keyRings/dev-keys",
      ),
      api.step_data(
          "copy finalized keys to release-keys.list finalized keyset artifacts",
          api.file.listdir(["firmware.keyblock", "key.keyblock"]),
      ),
      api.post_check(
          post_process.MustRun,
          "populate keyset work dir.copy firmware_key.vbpubk",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "populate keyset work dir.copy sub/kernel_subkey.vbpubk",
      ),
      api.post_check(
          post_process.StepCommandContains,
          "populate keyset work dir.copy DevPreMPKeys kernel_subkey.vbpubk",
          [
              "[START_DIR]/release-keys/keyset/public/DevPreMPKeys/"
              "kernel_subkey.vbpubk",
              "[START_DIR]/work/FooPreMPKeys/kernel_subkey.vbpubk",
          ],
      ),
      api.post_check(
          post_process.MustRun,
          "populate keyset work dir.write pkcs11-config.yaml",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy firmware.keyblock",
      ),
      api.post_check(
          post_process.MustRun,
          "copy finalized keys to release-keys.copy key.keyblock",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "prod-dry-run",
      api.properties(
          inbox_artifacts=["sub/kernel_subkey.vbpubk"],
          is_staging=False,
          dry_run=True,
      ),
      api.step_data(
          "copy finalized keys to release-keys.list finalized keyset artifacts",
          api.file.listdir(["key.keyblock"]),
      ),
      api.post_check(
          post_process.MustRun,
          "populate keyset work dir.copy sub/kernel_subkey.vbpubk",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "populate keyset work dir.copy DevPreMPKeys kernel_subkey.vbpubk",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "empty-kms-keyring-failure",
      api.properties(kms_keyring=""),
      api.post_check(
          post_process.DoesNotRun,
          "populate keyset work dir",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*`kms_keyring` must be non-empty\..*",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "no-artifacts-failure",
      api.step_data(
          "copy finalized keys to release-keys.list finalized keyset artifacts",
          api.file.listdir(["unrelated.txt", "key.bin"]),
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*No finalized keyset artifacts found.*",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "empty-patterns-failure",
      api.properties(patterns=[]),
      api.post_check(
          post_process.DoesNotRun,
          "copy finalized keys to release-keys",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*`patterns` must be non-empty\..*",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )
