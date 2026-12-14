# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Module providing helpers for keyset creation and operations."""

from collections.abc import Iterable, Sequence
import fnmatch
import re
from typing import Any
from PB.chromite.api import signing
from PB.go.chromium.org.luci.buildbucket.proto import build as build_pb2
from PB.go.chromium.org.luci.buildbucket.proto import common as common_pb2
from recipe_engine import recipe_api
from recipe_engine.recipe_api import StepFailure
from RECIPE_MODULES.chromeos.signing.api import STAGING_KEYSET

KEYSET_DIR_REGEX = re.compile(
    r"^([a-zA-Z0-9]+?)(MPKeys|PreMPKeys)(?:-v(\d+))?$",
    re.IGNORECASE,
)


class KeysetUtilsApi(recipe_api.RecipeApi):
  """A module to encapsulate helpers for keyset creation and operations."""

  def __init__(self, *args, **kwargs):
    super().__init__(*args, **kwargs)

  def create_hsm_request(
      self,
      request: signing.CreateKeysHsmRequest,
      release_keys_path: str,
      docker_image: str,
      is_staging: bool,
      work_dir: recipe_api.Path | str,
      build_target: str = "",
      is_mp: bool | None = None,
  ) -> tuple[signing.CreateKeysHsmRequest, str | None]:
    """Prepares a CreateKeysHsmRequest for SigningService.

    Sets mandatory runtime fields (docker_image, release_keys_checkout,
    work_dir, dry_run), validates project when dry_run is false, and calls
    calc_keyset_version to validate or deduce keyset_name.

    Args:
      request: CreateKeysHsmRequest properties passed from build input.
      release_keys_path: Path to the local release-keys repository checkout.
      docker_image: Docker image name and tag for signing operations.
      is_staging: True if running in a staging build environment.
      work_dir: Working directory path for intermediate artifacts.
      build_target: Optional build target name when keyset_name is unset.
      is_mp: Optional boolean indicating whether target keyset is MP.

    Returns:
      A tuple of (configured_request, error_message or None).
    """
    request.docker_image = docker_image
    request.release_keys_checkout = str(release_keys_path)
    request.work_dir = str(work_dir)
    # Default to dry run in staging.
    if not request.HasField("dry_run"):
      request.dry_run = is_staging
    if not request.dry_run and not request.project:
      return request, ("`project` (in `create_keys_hsm_request`) must be "
                       "specified when `dry_run` is false.")

    # Default to preMP.
    is_mp = is_mp if is_mp is not None else False

    version, error_msg = self.calc_keyset_version(request, release_keys_path,
                                                  build_target=build_target,
                                                  is_mp=is_mp)
    if error_msg:
      return request, error_msg

    if not request.keyset_name and version is not None:
      request.keyset_name = self.create_keyset_name(build_target, is_mp,
                                                    version)

    with self.m.step.nest("requested keyset") as pres:
      pres.logs["keyset_name"] = str(request.keyset_name)
    return request, None

  def finalize_hsm_request(
      self,
      request: signing.FinalizeKeysHsmRequest,
      release_keys_path: str,
      docker_image: str,
      is_staging: bool,
      work_dir: recipe_api.Path | str,
  ) -> signing.FinalizeKeysHsmRequest:
    """Prepares a FinalizeKeysHsmRequest for SigningService.

    Sets mandatory runtime fields (docker_image, release_keys_checkout,
    work_dir, dry_run), validates project when dry_run is false, and validates
    keyset_name.

    Args:
      request: FinalizeKeysHsmRequest properties passed from build input.
      release_keys_path: Path to the local release-keys repository checkout.
      docker_image: Docker image name and tag for signing operations.
      is_staging: True if running in a staging build environment.
      work_dir: Working directory path holding inbox/ and outbox/ artifacts.

    Returns:
      Configured FinalizeKeysHsmRequest message.
    """
    if not request.keyset_name:
      raise StepFailure(
          "`keyset_name` (in `finalize_keys_hsm_request`) must be specified.")

    keyset_dir = self.m.path.join(release_keys_path, "keyset/public",
                                  request.keyset_name)
    if self.m.path.exists(keyset_dir):
      raise StepFailure(f"Keyset `{request.keyset_name}` already exists in "
                        "`release-keys/keyset/public`.")

    request.docker_image = docker_image
    request.release_keys_checkout = str(release_keys_path)
    request.work_dir = str(work_dir)
    # Default to dry run in staging.
    if not request.HasField("dry_run"):
      request.dry_run = is_staging
    if not request.dry_run and not request.project:
      raise StepFailure(
          "`project` (in `finalize_keys_hsm_request`) must be specified when "
          "`dry_run` is false.")

    with self.m.step.nest("requested keyset") as pres:
      pres.logs["keyset_name"] = str(request.keyset_name)
    return request

  def calc_keyset_version(
      self,
      request: signing.CreateKeysHsmRequest,
      release_keys_path: str,
      build_target: str = "",
      is_mp: bool | None = None,
  ) -> tuple[int | None, str | None]:
    """Validates explicit keyset name or calcs next version for target.

    Args:
      request: CreateKeysHsmRequest message to update.
      release_keys_path: Path to cloned release-keys repo.
      build_target: Build target name used when keyset_name is unset.
      is_mp: True for MP keys (`MPKeys`), False for PreMP.

    Returns:
      A tuple of (version or None, error_string or None).
    """
    if request.keyset_name:
      keyset_dir = release_keys_path / "keyset/public" / request.keyset_name
      if self.m.path.exists(keyset_dir):
        return None, (f"Keyset `{request.keyset_name}` already exists in "
                      "`release-keys/keyset/public`.")
      return None, None

    target = build_target
    if not target:
      return None, ("Either `keyset_name` (in `create_keys_hsm_request`) or "
                    "`build_target` (in `properties`) must be specified.")

    with self.m.step.nest("calc next keyset version"):
      max_ver = self.find_highest_keyset_version(
          release_keys_path / "keyset/public",
          target,
          is_mp,
      )
      next_ver = max_ver + 1
      return next_ver, None

  def find_highest_keyset_version(
      self,
      keyset_pub_dir: Any,
      target: str,
      is_mp: bool,
  ) -> int:
    """Finds the highest existing integer version for target in keyset_pub_dir.

    Args:
      keyset_pub_dir: Path object for release-keys/keyset/public.
      target: Base build target name (e.g., 'atlas').
      is_mp: True if searching for MP keys (`MPKeys`), False for PreMP.

    Returns:
      Highest integer version found, or 0 if no matching directory exists.
    """
    found_paths = self.m.file.listdir("list existing keysets", keyset_pub_dir)
    max_ver = 0
    expected_suffix_lower = "mpkeys" if is_mp else "prempkeys"

    for p in found_paths:
      dirname = self.m.path.basename(p)
      m = KEYSET_DIR_REGEX.match(dirname)
      if (m and m.group(1).lower() == target.lower() and
          m.group(2).lower() == expected_suffix_lower):
        # v1 suffix is omitted.
        ver = int(m.group(3)) if m.group(3) else 1
        max_ver = max(max_ver, ver)
    return max_ver

  def create_keyset_name(
      self,
      target: str,
      is_mp: bool,
      next_ver: int,
  ) -> str:
    """Formats standard keyset name given target, MP status, and version.

    Args:
      target: Base build target name.
      is_mp: True if MP keyset, False if PreMP keyset.
      next_ver: Integer version to format (`1` omits suffix).

    Returns:
      Formatted keyset directory name string.
    """
    ver_suffix = "" if next_ver == 1 else f"-v{next_ver}"
    key_type = "MPKeys" if is_mp else "PreMPKeys"
    return f"{target[0].upper()}{target[1:]}{key_type}{ver_suffix}"

  def stage_quorum_inbox(
      self,
      work_keyset_dir: recipe_api.Path,
      inbox_dir: recipe_api.Path,
      artifacts_to_stage: list[str],
  ) -> list[recipe_api.Path]:
    """Stages quorum ceremony artifacts into a local directory.

    Args:
      work_keyset_dir: Directory containing intermediate keyset artifacts.
      inbox_dir: Destination directory to stage quorum inbox artifacts.
      artifacts_to_stage: Artifact file names or fnmatch glob patterns to stage.

    Returns:
      List of destination Paths copied into inbox_dir.
    """
    with self.m.step.nest("stage quorum inbox") as pres:
      if not artifacts_to_stage:
        raise StepFailure(
            "Quorum inbox staging failed: no artifacts specified to stage.")

      self.m.file.ensure_directory("ensure quorum inbox directory", inbox_dir)
      workdir_paths = self.m.file.listdir(
          "discover quorum inbox artifacts",
          work_keyset_dir,
      )
      artifact_filenames = sorted(
          {self.m.path.basename(p) for p in workdir_paths})
      pres.logs["found_artifacts"] = artifact_filenames

      to_stage = []
      missing_artifacts = []
      for pattern in artifacts_to_stage:
        matches = fnmatch.filter(artifact_filenames, pattern)
        if matches:
          to_stage.extend(matches)
        else:
          missing_artifacts.append(pattern)
      to_stage = list(dict.fromkeys(to_stage))

      missing_artifact_str = ""
      if missing_artifacts:
        missing_artifact_str = f"\nmissing {len(missing_artifacts)} artifact(s)"
        pres.logs["missing_artifacts"] = missing_artifacts

      if not to_stage:
        raise StepFailure(
            "Quorum inbox staging failed: none of the specified artifacts were found."
        )

      staged_paths = []
      for artifact in to_stage:
        dest_path = inbox_dir / artifact
        self.m.file.copy(f"stage {artifact}", work_keyset_dir / artifact,
                         dest_path)
        staged_paths.append(dest_path)

      pres.step_text = f"staged {len(staged_paths)} artifact(s){missing_artifact_str}"
      pres.logs["staged_artifacts"] = [
          self.m.path.basename(p) for p in staged_paths
      ]
      return staged_paths

  def prepare_quorum_notification(
      self,
      keyset_name: str,
      inbox_uri: str,
      is_staging: bool,
  ) -> None:
    """Prepares and emits notification email properties for quorum members.

    Args:
      keyset_name: Name of the keyset for which artifacts were generated.
      inbox_uri: URI of the quorum inbox artifacts.
      is_staging: True if running in a staging build environment.
    """
    with self.m.step.nest("prepare quorum notification") as pres:
      prefix = "[STAGING] " if is_staging else ""
      subject = f"{prefix}Quorum artifacts staged for {keyset_name}"
      body = (
          f"Quorum artifacts for `{keyset_name}` are ready for approval.\n\n"
          f"Quorum Inbox: {inbox_uri}")

      pres.logs["subject"] = subject
      pres.logs["body"] = body
      pres.step_text = f"{prefix}Prepared quorum notification for {keyset_name}"
      self.m.easy.set_properties_step(
          "set quorum notification properties",
          subject=subject,
          body=body,
          inbox_uri=inbox_uri,
      )

  def get_docker_image(self, build: build_pb2.Build) -> str:
    """Returns docker_image from the build, falling back to latest."""
    out_props = build.output.properties
    docker_image = (
        out_props["signing_docker_image"]
        if "signing_docker_image" in out_props else "")
    if not docker_image:
      docker_image = self.m.signing.signing_docker_image
      pres = self.m.step.active_result.presentation
      pres.status = self.m.step.WARNING
      pres.logs["warning"] = (
          f"Build {build.id} has no `signing_docker_image` output "
          f"property; falling back to `{docker_image}`.")
    return docker_image

  def _resolve_quorum_bucket(self, quorum_build: build_pb2.Build) -> str:
    """Returns the GCS quorum bucket from the pre-quorum build."""
    in_props = quorum_build.input.properties
    inbox_bucket = (
        str(in_props["quorum_inbox_bucket"])
        if "quorum_inbox_bucket" in in_props else "")
    if not inbox_bucket:
      raise StepFailure(f"Pre-quorum build {quorum_build.id} is missing "
                        "`quorum_inbox_bucket` input property.")
    return inbox_bucket

  def validate_quorum_build(
      self,
      quorum_build: build_pb2.Build,
      is_staging: bool = False,
      quorum_inbox_bucket: str = "",
  ) -> None:
    """Validates pre-quorum build status and bucket.

    In prod, mismatches for build of GSC bucket raise StepFailure. In staging, emit a warning.
    """
    current_bucket = self.m.buildbucket.build.builder.bucket
    with self.m.step.nest("validate quorum build") as pres:
      if not quorum_build.id:
        raise StepFailure(
            "Quorum build validation failed: `quorum_build_id` is required.")
      if quorum_build.status != common_pb2.SUCCESS:
        status_name = common_pb2.Status.Name(quorum_build.status)
        raise StepFailure(
            f"Pre-quorum build {quorum_build.id} has status {status_name}; "
            "expected SUCCESS.")

      quorum_bucket = quorum_build.builder.bucket
      gcs_bucket = self._resolve_quorum_bucket(quorum_build)
      pres.logs["current_bucket"] = current_bucket
      pres.logs["quorum_bucket"] = quorum_bucket
      pres.logs["gcs_bucket"] = gcs_bucket

      mismatches = []
      if not current_bucket or quorum_bucket != current_bucket:
        mismatches.append(f"Pre-quorum build {quorum_build.id} is from bucket "
                          f"`{quorum_bucket}`, expected `{current_bucket}`.")
      if quorum_inbox_bucket and quorum_inbox_bucket != gcs_bucket:
        mismatches.append(
            f"Quorum bucket `{quorum_inbox_bucket}` does not match "
            f"pre-quorum build bucket `{gcs_bucket}`.")

      if mismatches:
        msg = "\n".join(mismatches)
        if not is_staging:
          raise StepFailure(msg)
        pres.status = self.m.step.WARNING
        pres.logs["warning"] = msg
        pres.step_text = "bucket mismatch warning"
      else:
        pres.step_text = f"validated bucket `{quorum_bucket}`"

  def get_quorum_inbox(
      self,
      quorum_build: build_pb2.Build,
      keyset_name: str,
  ) -> tuple[str, str]:
    """Returns (bucket, inbox_path) for Stage 1 quorum inbox artifacts."""
    bucket = self._resolve_quorum_bucket(quorum_build)
    return bucket, f"quorum_inbox/{keyset_name}/{quorum_build.id}"

  def get_quorum_outbox(
      self,
      quorum_build: build_pb2.Build,
      keyset_name: str,
  ) -> tuple[str, str]:
    """Returns (bucket, outbox_path) for Stage 2 quorum outbox artifacts."""
    bucket = self._resolve_quorum_bucket(quorum_build)
    return bucket, f"quorum_outbox/{keyset_name}/{quorum_build.id}"

  def download_quorum_artifacts(
      self,
      work_dir: recipe_api.Path,
      quorum_build: build_pb2.Build,
      keyset_name: str,
  ) -> tuple[list[str], list[str]]:
    """Downloads quorum inbox and outbox artifacts from GCS into work_dir."""
    with self.m.step.nest("download quorum artifacts") as pres:
      inbox_bucket, inbox_path = self.get_quorum_inbox(quorum_build,
                                                       keyset_name)
      outbox_bucket, outbox_path = self.get_quorum_outbox(
          quorum_build, keyset_name)

      inbox_dir = work_dir / "inbox"
      outbox_dir = work_dir / "outbox"
      self.m.file.ensure_directory("ensure local quorum inbox dir", inbox_dir)
      self.m.file.ensure_directory("ensure local quorum outbox dir", outbox_dir)

      self.m.gsutil.download(
          bucket=inbox_bucket,
          source=f"{inbox_path}/*",
          dest=inbox_dir,
          args=["-r"],
          name="download quorum inbox",
      )
      self.m.gsutil.download(
          bucket=outbox_bucket,
          source=f"{outbox_path}/*",
          dest=outbox_dir,
          args=["-r"],
          name="download quorum outbox",
      )

      inbox_paths = self.m.file.listdir(
          "list quorum inbox artifacts",
          inbox_dir,
          recursive=True,
      )
      outbox_paths = self.m.file.listdir(
          "list quorum outbox artifacts",
          outbox_dir,
          recursive=True,
      )
      inbox_artifacts = sorted(
          self.m.path.relpath(p, inbox_dir) for p in inbox_paths)
      outbox_artifacts = sorted(
          self.m.path.relpath(p, outbox_dir) for p in outbox_paths)

      pres.logs["inbox_uri"] = f"gs://{inbox_bucket}/{inbox_path}/"
      pres.logs["outbox_uri"] = f"gs://{outbox_bucket}/{outbox_path}/"
      pres.logs["inbox_artifacts"] = inbox_artifacts
      pres.logs["outbox_artifacts"] = outbox_artifacts
      pres.step_text = (f"downloaded {len(inbox_artifacts)} inbox and "
                        f"{len(outbox_artifacts)} outbox artifact(s)")
      return inbox_artifacts, outbox_artifacts

  def populate_keyset_work_dir(
      self,
      work_dir: recipe_api.Path,
      keyset_name: str,
      inbox_artifacts: Iterable[str],
      release_keys_path: recipe_api.Path,
      kms_keyring: str,
      is_staging: bool = False,
      dry_run: bool = False,
  ) -> recipe_api.Path:
    """Creates a work_keyset_dir with flattened inbox keys and pkcs11-config.

    Args:
      work_dir: Working directory holding downloaded inbox/ artifacts.
      keyset_name: Target keyset directory name under work_dir.
      inbox_artifacts: Relative artifact paths downloaded into work_dir/inbox.
      release_keys_path: Path to the local release-keys repository checkout.
      kms_keyring: Cloud KMS key ring resource name (supports {keyset_name}).
      is_staging: True if running in a staging build environment.
      dry_run: True if dry-run/mocks are enabled.

    Returns:
      Configured work_keyset_dir Path.
    """
    if not kms_keyring:
      raise StepFailure("`kms_keyring` must be non-empty.")

    work_keyset_dir = work_dir / keyset_name
    with self.m.step.nest("populate keyset work dir"):
      self.m.file.ensure_directory("ensure work keyset dir", work_keyset_dir)
      for artifact in inbox_artifacts:
        basename = self.m.path.basename(artifact)
        if is_staging and dry_run and basename == "kernel_subkey.vbpubk":
          continue
        self.m.file.copy(
            f"copy {artifact}",
            work_dir / "inbox" / artifact,
            work_keyset_dir / basename,
        )

      if is_staging and dry_run:
        # Staging dry-runs skip Cloud KMS key import and sign kernel keyblocks
        # with a shared staging keyring instead, so verify against the
        # matching DevPreMPKeys kernel_subkey.vbpubk.
        self.m.file.copy(
            f"copy {STAGING_KEYSET} kernel_subkey.vbpubk",
            release_keys_path / "keyset/public" / STAGING_KEYSET /
            "kernel_subkey.vbpubk",
            work_keyset_dir / "kernel_subkey.vbpubk",
        )

      keyring = kms_keyring.format(keyset_name=keyset_name)
      pkcs11_config = "\n".join([
          "---",
          "skip_fork_handlers: true",
          "tokens:",
          f'  - key_ring: "{keyring}"',
          'log_directory: "/var/log/cloudkms-logs"',
          "allow_software_keys: true",
          "",
      ])
      self.m.file.write_text(
          "write pkcs11-config.yaml",
          work_keyset_dir / "pkcs11-config.yaml",
          pkcs11_config,
      )
    return work_keyset_dir

  def copy_finalized_keys(
      self,
      work_keyset_dir: recipe_api.Path,
      release_keys_path: recipe_api.Path,
      keyset_name: str,
      patterns: Sequence[str],
  ) -> None:
    """Copies finalized keyset artifacts matching patterns into release-keys.

    Args:
      work_keyset_dir: Working keyset directory with finalized artifacts.
      release_keys_path: Path to the local release-keys repository checkout.
      keyset_name: Target keyset directory name under keyset/public.
      patterns: Relative path or fnmatch glob patterns of artifacts to copy.
    """
    if not patterns:
      raise StepFailure("`patterns` must be non-empty.")

    repo_keyset_dir = release_keys_path / "keyset/public" / keyset_name
    with self.m.step.nest("copy finalized keys to release-keys") as pres:
      work_paths = self.m.file.listdir(
          "list finalized keyset artifacts",
          work_keyset_dir,
          recursive=True,
      )
      rel_paths = sorted(
          self.m.path.relpath(p, work_keyset_dir) for p in work_paths)
      to_copy = sorted({
          rel_path for pattern in patterns
          for rel_path in fnmatch.filter(rel_paths, pattern)
      })
      if not to_copy:
        raise StepFailure(
            f"No finalized keyset artifacts found in {work_keyset_dir}.")

      self.m.file.ensure_directory("ensure release-keys keyset dir",
                                   repo_keyset_dir)
      for rel_path in to_copy:
        dest_path = repo_keyset_dir / rel_path
        if not self.m.path.isdir(dest_path.parent):
          self.m.file.ensure_directory(
              f"ensure release-keys dir {self.m.path.dirname(rel_path)}",
              dest_path.parent,
          )
        self.m.file.copy(
            f"copy {rel_path}",
            work_keyset_dir / rel_path,
            dest_path,
        )

      pres.step_text = f"copied {len(to_copy)} artifact(s)"
      pres.logs["copied_artifacts"] = to_copy
