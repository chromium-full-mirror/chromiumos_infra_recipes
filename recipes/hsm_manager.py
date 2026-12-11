# Copyright 2025 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Recipe for performing various operations against the online HSMs."""

from PB.chromite.api.signing import CreateKeysHsmRequest
from PB.chromite.api.signing import FinalizeKeysHsmRequest
from PB.recipes.chromeos.hsm_manager import HSMManagerProperties
from PB.go.chromium.org.luci.buildbucket.proto import (
    builder_common as builder_common_pb2,)
from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb2
from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2
from PB.recipe_engine import result as result_pb2
from recipe_engine import post_process
from recipe_engine.recipe_api import RecipeApi
from recipe_engine.recipe_api import StepFailure
from recipe_engine.recipe_test_api import RecipeTestApi

DEPS = [
    "recipe_engine/buildbucket",
    "recipe_engine/context",
    "recipe_engine/file",
    "recipe_engine/path",
    "recipe_engine/properties",
    "recipe_engine/step",
    "depot_tools/gsutil",
    "build_menu",
    "cros_build_api",
    "cros_try",
    "easy",
    "gerrit",
    "git",
    "keyset_utils",
    "signing",
    "src_state",
]

PROPERTIES = HSMManagerProperties


def RunSteps(api: RecipeApi, properties: HSMManagerProperties):
  if not properties.bug:
    raise StepFailure("`bug` is a required property.")

  has_create = properties.HasField("create_keys_hsm_request")
  has_finalize = properties.HasField("finalize_keys_hsm_request")
  if has_create == has_finalize:
    raise StepFailure(
        "Properties must include either `create_keys_hsm_request` or "
        "`finalize_keys_hsm_request`.")

  with api.step.nest("set up dependencies"):
    api.git.clone(
        "https://chromium.googlesource.com/chromiumos/chromite/",
        target_path=api.src_state.workspace_path / "infra/chromite-HEAD",
        branch="main",
        single_branch=True,
    )

    api.git.clone(
        "https://chromium.googlesource.com/chromiumos/chromite/",
        target_path=api.src_state.workspace_path / "infra/chromite",
        branch="main",
        single_branch=True,
    )

    release_keys_path = api.src_state.workspace_path.joinpath(
        "src/platform/signing/keys")
    api.git.clone(
        "https://chrome-internal.googlesource.com/chromeos/platform/release-keys",
        target_path=release_keys_path,
        branch="main",
        single_branch=True,
    )

  if has_create:
    return create_hsm_keys(api, properties, release_keys_path)
  return finalize_hsm_keys(api, properties, release_keys_path)


def create_hsm_keys(api: RecipeApi, properties: HSMManagerProperties,
                    release_keys_path):
  with api.step.nest("create HSM keys"):
    docker_image = api.signing.signing_docker_image
    api.step(
        "docker auth",
        [
            "gcloud",
            "auth",
            "configure-docker",
            "us-docker.pkg.dev",
        ],
    )
    api.step(
        "docker pull",
        [
            "docker",
            "pull",
            docker_image,
        ],
    )
    api.easy.set_properties_step(signing_docker_image=docker_image)

    is_staging = api.build_menu.is_staging
    work_dir = api.path.mkdtemp(prefix="hsm_keygen_work_")
    create_keys_hsm_request, error_msg = api.keyset_utils.create_hsm_request(
        properties.create_keys_hsm_request,
        release_keys_path,
        docker_image,
        is_staging,
        build_target=properties.build_target,
        is_mp=properties.is_mp if properties.HasField("is_mp") else None,
        work_dir=work_dir,
    )
    if error_msg:
      return result_pb2.RawResult(
          status=common_pb2.FAILURE,
          summary_markdown=f"Keyset Validation Failed\n\n{error_msg}",
      )

    api.cros_build_api.SigningService.CreateKeysHsm(create_keys_hsm_request)

    summary_markdown = f"Keyset created: {create_keys_hsm_request.keyset_name}"
    if properties.quorum_artifacts_to_stage and properties.quorum_inbox_bucket:
      keyset_work_dir = work_dir / create_keys_hsm_request.keyset_name
      quorum_inbox = api.path.mkdtemp(prefix="quorum_inbox_")
      api.keyset_utils.stage_quorum_inbox(
          keyset_work_dir,
          quorum_inbox,
          list(properties.quorum_artifacts_to_stage),
      )

      build_id = api.buildbucket.build.id or 0
      dest_path = f"quorum_inbox/{create_keys_hsm_request.keyset_name}/{build_id}"
      api.gsutil.upload(
          source=quorum_inbox,
          bucket=properties.quorum_inbox_bucket,
          dest=dest_path,
          args=["-r"],
          name="upload to quorum inbox",
      )
      inbox_uri = f"gs://{properties.quorum_inbox_bucket}/{dest_path}"
      api.easy.set_properties_step(quorum_inbox_uri=inbox_uri)
      api.keyset_utils.prepare_quorum_notification(
          keyset_name=create_keys_hsm_request.keyset_name,
          inbox_uri=inbox_uri,
          is_staging=is_staging,
      )
      summary_markdown += f"\n\nStaged quorum inbox: `{inbox_uri}`"
    return result_pb2.RawResult(
        status=common_pb2.SUCCESS,
        summary_markdown=summary_markdown,
    )


def finalize_hsm_keys(api: RecipeApi, properties: HSMManagerProperties,
                      release_keys_path):
  with api.step.nest("finalize HSM keys"):
    for prop, value in (
        ("quorum_build_id", properties.quorum_build_id),
        ("kms_keyring", properties.kms_keyring),
        ("keyset_patterns", properties.keyset_patterns),
    ):
      if not value:
        raise StepFailure(f"`{prop}` is a required property.")

    is_staging = api.build_menu.is_staging
    quorum_build = api.buildbucket.get(
        properties.quorum_build_id,
        step_name="get quorum build",
    )
    docker_image = api.keyset_utils.get_docker_image(quorum_build)
    api.keyset_utils.validate_quorum_build(
        quorum_build,
        is_staging=is_staging,
        quorum_inbox_bucket=properties.quorum_inbox_bucket,
    )

    api.step(
        "docker auth",
        [
            "gcloud",
            "auth",
            "configure-docker",
            "us-docker.pkg.dev",
        ],
    )
    api.step(
        "docker pull",
        [
            "docker",
            "pull",
            docker_image,
        ],
    )

    work_dir = api.path.mkdtemp(prefix="hsm_finalize_work_")
    finalize_request = api.keyset_utils.finalize_hsm_request(
        properties.finalize_keys_hsm_request,
        release_keys_path,
        docker_image,
        is_staging,
        work_dir=work_dir,
    )

    inbox_bucket, inbox_path = api.keyset_utils.get_quorum_inbox(
        quorum_build,
        finalize_request.keyset_name,
    )
    outbox_bucket, outbox_path = api.keyset_utils.get_quorum_outbox(
        quorum_build,
        finalize_request.keyset_name,
    )
    inbox_artifacts, outbox_artifacts = (
        api.keyset_utils.download_quorum_artifacts(
            work_dir=work_dir,
            quorum_build=quorum_build,
            keyset_name=finalize_request.keyset_name,
        ))

    work_keyset_dir = api.keyset_utils.populate_keyset_work_dir(
        work_dir=work_dir,
        keyset_name=finalize_request.keyset_name,
        inbox_artifacts=inbox_artifacts,
        release_keys_path=release_keys_path,
        kms_keyring=properties.kms_keyring,
        is_staging=is_staging,
        dry_run=finalize_request.dry_run,
    )

    api.cros_build_api.SigningService.FinalizeKeysHsm(finalize_request)

    api.keyset_utils.copy_finalized_keys(
        work_keyset_dir=work_keyset_dir,
        release_keys_path=release_keys_path,
        keyset_name=finalize_request.keyset_name,
        patterns=list(properties.keyset_patterns),
    )

    abandon_cl = finalize_request.dry_run or is_staging
    change_url = _create_commit(
        api,
        release_keys_path=release_keys_path,
        keyset_name=finalize_request.keyset_name,
        bug=properties.bug,
        is_staging=is_staging,
        abandon_cl=abandon_cl,
    )

    cl_label = ("Release-keys CL (abandoned)"
                if abandon_cl else "Release-keys CL")
    summary_lines = [
        f"Keyset finalized: {finalize_request.keyset_name}",
        "",
        f"- Quorum inbox (`gs://{inbox_bucket}/{inbox_path}/`): "
        f"{len(inbox_artifacts)} artifact(s)",
        f"- Quorum outbox (`gs://{outbox_bucket}/{outbox_path}/`): "
        f"{len(outbox_artifacts)} artifact(s)",
        f"- {cl_label}: {change_url}",
    ]
    return result_pb2.RawResult(
        status=common_pb2.SUCCESS,
        summary_markdown="\n".join(summary_lines),
    )


def _create_commit(
    api: RecipeApi,
    release_keys_path,
    keyset_name: str,
    bug: int,
    is_staging: bool,
    abandon_cl: bool,
) -> str:
  """Regenerates keyset files, commits, and uploads a release-keys CL."""
  with api.step.nest("commit keyset to release-keys"), api.context(
      cwd=release_keys_path):
    commit_lines = [
        f"Create HSM keys for {keyset_name}",
        "",
        f"Generated by hsm-manager, see {api.buildbucket.build_url()} for "
        "job details.",
    ]
    if is_staging:
      commit_lines += [
          "This CL was created for staging, it is not meant to be submitted."
      ]
    commit_lines += [
        "",
        f"BUG=b:{bug}",
        "TEST=CQ",
    ]

    api.step(
        "regenerate generated files",
        [
            "./keyset/public/scripts/regenerate_keysets.sh",
            f"../{keyset_name}",
        ],
    )

    api.git.add_all()
    api.git.commit("\n".join(commit_lines) + "\n")

    reviewers = [] if abandon_cl else ["croskeymanagers@google.com"]
    invoker = api.cros_try.get_invoker()
    change = api.gerrit.create_change(
        "chromeos/platform/release-keys",
        project_path=release_keys_path,
        non_repo_checkout=True,
        reviewers=reviewers,
        ccs=[invoker] if invoker else [],
    )
    change_url = api.gerrit.parse_gerrit_change_url(change)
    api.easy.set_properties_step(keyset_commit=change_url)

    if abandon_cl:
      api.gerrit.abandon_change(change)

  return change_url


def GenTests(api: RecipeTestApi):
  quorum_build = build_pb2.Build(
      id=87654321,
      status=common_pb2.SUCCESS,
      builder=builder_common_pb2.BuilderID(
          project="chromeos",
          bucket="prod",
          builder="hsm-manager",
      ),
      input=build_pb2.Build.Input(
          properties=api.buildbucket.dict_to_struct({
              "quorum_inbox_bucket": "test-quorum-bucket",
          })),
      output=build_pb2.Build.Output(
          properties=api.buildbucket.dict_to_struct({
              "signing_docker_image":
                  "us-docker.pkg.dev/chromeos-release-bot/signing/"
                  "signing:quorum-123",
          })),
  )

  test_keyring = "projects/example/locations/us/keyRings/{keyset_name}"
  test_patterns = ["*.keyblock", "firmware_*.vbpubk"]
  yield api.test(
      "hsm-create-keys",
      api.properties(
          HSMManagerProperties(
              create_keys_hsm_request=CreateKeysHsmRequest(
                  keyset_name="FooPreMPKeys", project="prod"), bug=12345)),
      api.post_check(
          post_process.PropertyEquals,
          "signing_docker_image",
          "us-docker.pkg.dev/chromeos-release-bot/signing/signing:latest:",
      ),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.call chromite.api.SigningService/CreateKeysHsm"),
      api.post_check(
          post_process.DoesNotRun,
          "create HSM keys.stage quorum inbox",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "create HSM keys.gsutil upload to quorum inbox",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "create HSM keys.prepare quorum notification",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "staging-hsm-create-keys",
      api.buildbucket.build(
          build_pb2.Build(
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="staging",
                  builder="staging-hsm-manager",
              ))),
      api.properties(
          HSMManagerProperties(
              create_keys_hsm_request=CreateKeysHsmRequest(
                  keyset_name="FooPreMPKeys"),
              bug=12345,
              quorum_artifacts_to_stage=["artifact_a.bin", "artifact_b.json"],
              quorum_inbox_bucket="test-quorum-bucket",
              kms_keyring=test_keyring,
              keyset_patterns=test_patterns,
          )),
      api.step_data(
          "create HSM keys.stage quorum inbox.discover quorum inbox artifacts",
          api.file.listdir(["artifact_a.bin", "artifact_b.json", "other.txt"]),
      ),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.call chromite.api.SigningService/CreateKeysHsm"),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.stage quorum inbox",
      ),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.gsutil upload to quorum inbox",
      ),
      api.post_check(
          post_process.PropertyEquals,
          "quorum_inbox_uri",
          "gs://test-quorum-bucket/quorum_inbox/FooPreMPKeys/0",
      ),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.prepare quorum notification",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*Staged quorum inbox: `gs://test-quorum-bucket/quorum_inbox/FooPreMPKeys/.*`",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "missing-bug",
      api.properties(
          HSMManagerProperties(
              create_keys_hsm_request=CreateKeysHsmRequest(
                  keyset_name="FooPreMPKeys")),
      ),
      api.post_check(post_process.SummaryMarkdown,
                     "`bug` is a required property."),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "missing-request",
      api.properties(
          HSMManagerProperties(bug=123),
      ),
      api.post_check(
          post_process.SummaryMarkdown,
          "Properties must include either `create_keys_hsm_request` or "
          "`finalize_keys_hsm_request`.",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "hsm-create-keys-calc-next",
      api.properties(
          HSMManagerProperties(
              create_keys_hsm_request=CreateKeysHsmRequest(project="prod"),
              build_target="atlas", is_mp=True, bug=12345)),
      api.step_data(
          "create HSM keys.calc next keyset version.list existing keysets",
          api.file.listdir(["AtlasMPKeys-v2"]),
      ),
      api.post_check(
          post_process.MustRun,
          "create HSM keys.call chromite.api.SigningService/CreateKeysHsm"),
      api.post_check(post_process.LogEquals, 'create HSM keys.requested keyset',
                     'keyset_name', 'AtlasMPKeys-v3'),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "hsm-create-keyset-exists-failure",
      api.properties(
          HSMManagerProperties(
              create_keys_hsm_request=CreateKeysHsmRequest(
                  keyset_name="AtlasMPKeys-v2", project="prod"), bug=12345)),
      api.path.exists(api.src_state.workspace_path /
                      "src/platform/signing/keys/keyset/public/AtlasMPKeys-v2"),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*Keyset `AtlasMPKeys-v2` already exists.*",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "hsm-finalize-keys",
      api.buildbucket.build(
          build_pb2.Build(
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="prod",
                  builder="hsm-manager",
              ),
              tags=[
                  common_pb2.StringPair(
                      key="tryjob-launcher",
                      value="test@google.com",
                  ),
              ],
          )),
      api.properties(
          HSMManagerProperties(
              finalize_keys_hsm_request=FinalizeKeysHsmRequest(
                  keyset_name="FooPreMPKeys", project="prod"),
              bug=12345,
              quorum_build_id=87654321,
              kms_keyring=test_keyring,
              keyset_patterns=test_patterns,
          )),
      api.buildbucket.simulated_get(
          quorum_build,
          step_name="finalize HSM keys.get quorum build",
      ),
      api.step_data(
          "finalize HSM keys.download quorum artifacts."
          "list quorum inbox artifacts",
          api.file.listdir(["inbox1", "inbox2"]),
      ),
      api.step_data(
          "finalize HSM keys.download quorum artifacts."
          "list quorum outbox artifacts",
          api.file.listdir(["out/box"]),
      ),
      api.step_data(
          "finalize HSM keys.copy finalized keys to release-keys."
          "list finalized keyset artifacts",
          api.file.listdir([
              "firmware.keyblock",
              "firmware_key.vbpubk",
              "key.vbprivk",
              "other_key.vbpubk",
              "pkcs11-config.yaml",
          ]),
      ),
      api.post_check(
          post_process.StepTextEquals,
          "finalize HSM keys.validate quorum build",
          "validated bucket `prod`",
      ),
      api.post_check(
          post_process.StepCommandContains,
          "finalize HSM keys.docker pull",
          [
              "docker",
              "pull",
              "us-docker.pkg.dev/chromeos-release-bot/signing/"
              "signing:quorum-123",
          ],
      ),
      api.post_check(
          post_process.MustRun,
          "finalize HSM keys.populate keyset work dir",
      ),
      api.post_check(
          post_process.LogContains,
          "finalize HSM keys.call chromite.api.SigningService/FinalizeKeysHsm",
          "request",
          [
              "us-docker.pkg.dev/chromeos-release-bot/signing/"
              "signing:quorum-123"
          ],
      ),
      api.post_check(
          post_process.StepTextEquals,
          "finalize HSM keys.copy finalized keys to release-keys",
          "copied 2 artifact(s)",
      ),
      api.post_check(
          post_process.StepCommandContains,
          "finalize HSM keys.commit keyset to release-keys."
          "regenerate generated files",
          ["./keyset/public/scripts/regenerate_keysets.sh", "../FooPreMPKeys"],
      ),
      api.post_check(
          post_process.StepCommandContains,
          "finalize HSM keys.commit keyset to release-keys."
          "create gerrit change for chromeos/platform/release-keys.git_cl upload",
          [
              "--reviewers",
              "croskeymanagers@google.com",
              "--cc",
              "test@google.com",
          ],
      ),
      api.post_check(
          post_process.PropertyEquals,
          "keyset_commit",
          "https://chromium-review.googlesource.com/c/"
          "chromeos/platform/release-keys/+/1",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "finalize HSM keys.commit keyset to release-keys.abandon CL 1",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r"(?s)Keyset finalized: FooPreMPKeys.*2 artifact\(s\).*1 artifact\(s\)"
          r".*Release-keys CL: https://chromium-review\.googlesource\.com/c/"
          r"chromeos/platform/release-keys/\+/1",
      ),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "hsm-finalize-keys-fallback-docker-image",
      api.buildbucket.build(
          build_pb2.Build(
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="staging",
                  builder="staging-hsm",
              ))),
      api.properties(
          HSMManagerProperties(
              finalize_keys_hsm_request=FinalizeKeysHsmRequest(
                  keyset_name="FooPreMPKeys", dry_run=True),
              bug=12345,
              quorum_build_id=87654321,
              kms_keyring=test_keyring,
              keyset_patterns=test_patterns,
          )),
      api.buildbucket.simulated_get(
          build_pb2.Build(
              id=87654321,
              status=common_pb2.SUCCESS,
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="staging",
                  builder="staging-hsm",
              ),
              input=build_pb2.Build.Input(
                  properties=api.buildbucket.dict_to_struct({
                      "quorum_inbox_bucket": "test-quorum-bucket",
                  })),
          ),
          step_name="finalize HSM keys.get quorum build",
      ),
      api.step_data(
          "finalize HSM keys.copy finalized keys to release-keys."
          "list finalized keyset artifacts",
          api.file.listdir(["firmware.keyblock"]),
      ),
      api.post_check(
          post_process.StepWarning,
          "finalize HSM keys.get quorum build",
      ),
      api.post_check(
          post_process.LogContains,
          "finalize HSM keys.get quorum build",
          "warning",
          ["falling back to"],
      ),
      api.post_check(
          post_process.LogContains,
          "finalize HSM keys.call chromite.api.SigningService/FinalizeKeysHsm",
          "request",
          ["us-docker.pkg.dev/chromeos-release-bot/signing/signing:latest:"],
      ),
      api.post_check(
          post_process.MustRun,
          "finalize HSM keys.commit keyset to release-keys.abandon CL 1"),
      api.post_process(post_process.DropExpectation),
  )

  yield api.test(
      "hsm-finalize-validation-failure",
      api.buildbucket.build(
          build_pb2.Build(
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="prod",
                  builder="hsm",
              ))),
      api.properties(
          HSMManagerProperties(
              finalize_keys_hsm_request=FinalizeKeysHsmRequest(
                  keyset_name="FooPreMPKeys"),
              bug=12345,
              quorum_build_id=87654321,
              kms_keyring=test_keyring,
              keyset_patterns=test_patterns,
          )),
      api.buildbucket.simulated_get(
          build_pb2.Build(
              id=87654321,
              status=common_pb2.SUCCESS,
              builder=builder_common_pb2.BuilderID(
                  project="chromeos",
                  bucket="staging",
                  builder="staging-hsm",
              ),
              input=build_pb2.Build.Input(
                  properties=api.buildbucket.dict_to_struct({
                      "quorum_inbox_bucket": "test-quorum-bucket",
                  })),
          ),
          step_name="finalize HSM keys.get quorum build",
      ),
      api.post_check(
          post_process.DoesNotRun,
          "finalize HSM keys.docker pull",
      ),
      api.post_check(
          post_process.SummaryMarkdownRE,
          r".*Pre-quorum build 87654321 is from bucket `staging`, expected `prod`\..*",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )

  yield api.test(
      "hsm-finalize-missing-quorum-build-id",
      api.properties(
          HSMManagerProperties(
              finalize_keys_hsm_request=FinalizeKeysHsmRequest(
                  keyset_name="FooPreMPKeys"),
              bug=12345,
              kms_keyring=test_keyring,
              keyset_patterns=test_patterns,
          )),
      api.post_check(
          post_process.SummaryMarkdown,
          "`quorum_build_id` is a required property.",
      ),
      api.post_process(post_process.DropExpectation),
      status="FAILURE",
  )
