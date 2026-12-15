-- Schema of the firmware build metadata databases (b/571108483, b/571108918,
-- b/549841408).
--
-- Both `build_metadata` and `build_metadata_staging` in the `firmware-metadata`
-- instance of the `firmware-bigquery` project use it. To apply it to a new
-- database or to add the statements of a later change:
--   gcloud spanner databases ddl update <database> \
--     --instance=firmware-metadata --project=firmware-bigquery \
--     --ddl-file=schema.sql
--
-- publish_target_configs.py writes Builds, BuildTargets, ConfigSets and
-- ConfigSymbols. One config set holds the resolved Kconfig symbols of a target
-- and is stored once, however many builds produce it.
-- FirmwareRegressions and FoundInstances store tracked firmware regressions and
-- their resolved bad firmware version ranges (auto_qual.FirmwareRegression,
-- FoundInstance and BadFirmwareRecord). PinnedFirmwareAlerts records detected
-- bad firmware pins so fw-bugs files at most one Buganizer issue per
-- (RegressionId, Model).

-- One row per build that published configs. Branch and ManifestCommitId are the
-- branch and the commit of the manifest that the build synced, which pins the
-- revision of every project.
CREATE TABLE Builds (
  BuildId INT64 NOT NULL,
  Builder STRING(256) NOT NULL,
  Bucket STRING(64) NOT NULL,
  BuildNumber INT64,
  StartTime TIMESTAMP NOT NULL,
  Branch STRING(256) NOT NULL,
  ManifestCommitId STRING(64) NOT NULL,
  Milestone INT64,
  PlatformVersion STRING(64),
  WrittenAt TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true)
) PRIMARY KEY (BuildId);

-- One row per config of a target of a build. Kind says which config it is:
-- 'ec-ro' and 'ec-rw' for the RO and RW Kconfigs of an EC target, 'ec' when a
-- target builds a single image, and 'coreboot', 'depthcharge' or 'libpayload'
-- for the Kconfig of a component of an AP image. Components holds the
-- Devicetree components of an EC target as a JSON array and ConfigHash points
-- at the config set.
CREATE TABLE BuildTargets (
  BuildId INT64 NOT NULL,
  Platform STRING(128) NOT NULL,
  Target STRING(128) NOT NULL,
  Kind STRING(32) NOT NULL,
  TarballUri STRING(MAX),
  ConfigHash STRING(64),
  Components JSON
) PRIMARY KEY (BuildId, Platform, Target, Kind),
  INTERLEAVE IN PARENT Builds ON DELETE CASCADE;

-- How a config of a target changed over the builds.
CREATE INDEX BuildTargetsByTarget
  ON BuildTargets(Target, Platform, Kind, BuildId DESC) STORING (ConfigHash);

-- A config set is complete once its ConfigSets row exists, because the row is
-- written after all of its ConfigSymbols rows.
CREATE TABLE ConfigSets (
  ConfigHash STRING(64) NOT NULL,
  SymbolCount INT64 NOT NULL,
  WrittenAt TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true)
) PRIMARY KEY (ConfigHash);

CREATE TABLE ConfigSymbols (
  ConfigHash STRING(64) NOT NULL,
  Name STRING(256) NOT NULL,
  Value STRING(MAX) NOT NULL
) PRIMARY KEY (ConfigHash, Name);

-- Which config sets have a symbol, and with which value.
CREATE INDEX ConfigSymbolsByName ON ConfigSymbols(Name) STORING (Value);

-- One row per symbol of every config of every target of every build, for
-- exploring. For example, the builds in which a target enabled CONFIG_FOO:
--   SELECT BuildId, Builder, Branch, StartTime FROM TargetConfigs
--   WHERE Target = 'krabby' AND Kind = 'ec-rw' AND Name = 'CONFIG_FOO'
--   ORDER BY BuildId DESC
CREATE VIEW TargetConfigs SQL SECURITY INVOKER AS
SELECT
  t.BuildId, b.Builder, b.Branch, b.StartTime, t.Platform, t.Target, t.Kind,
  s.Name, s.Value
FROM BuildTargets AS t
JOIN Builds AS b ON b.BuildId = t.BuildId
JOIN ConfigSymbols AS s ON s.ConfigHash = t.ConfigHash;

-- One row per tracked firmware regression (auto_qual.FirmwareRegression in
-- chromiumos/infra/proto/src/auto_qual/firmware_regression.proto). Criteria
-- holds the RegressionCriteria proto (start and fix ConditionExpression trees)
-- as proto3 JSON, and SpecHash is its hex sha256.
CREATE TABLE FirmwareRegressions (
  RegressionId INT64 NOT NULL,
  PrimaryIssueId INT64 NOT NULL,
  RelatedIssueIds ARRAY<INT64>,
  ImpactSummary STRING(MAX) NOT NULL,
  -- 5-level hierarchical enforcement policy where each level implies all
  -- restrictions below it: 'BLOCK_FLASH', 'BLOCK_TEST', 'BLOCK_RELEASE',
  -- 'WARN_RELEASE', or 'INFORM' (legacy aliases 'BLOCK' -> 'BLOCK_TEST' and
  -- 'WARN' -> 'WARN_RELEASE' remain accepted by all consumers).
  Enforcement STRING(32) NOT NULL,
  Owner STRING(128),
  Criteria JSON NOT NULL,
  SpecHash STRING(64),
  ValidationStatus STRING(32),
  ValidationErrors ARRAY<STRING(MAX)>,
  AnalyzerVersion STRING(64),
  LastAnalyzedTime TIMESTAMP,
  BranchCursors JSON,
  WrittenAt TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true)
) PRIMARY KEY (RegressionId);

CREATE INDEX FirmwareRegressionsByIssue
  ON FirmwareRegressions(PrimaryIssueId);

-- One row per contiguous affected firmware version range on a target and branch
-- (auto_qual.FoundInstance), populated by the regression analyzer or directly
-- for version-range blocks. Empty Platform, Target, Kind or Branch strings act
-- as wildcards matching any value. NULL LastMajor/LastMinor/LastPatch means
-- affected through ToT on Branch. StartChanges, FixChanges and AffectedReleases
-- hold the repeated ChangeRef and AffectedRelease messages as proto3 JSON
-- arrays.
CREATE TABLE FoundInstances (
  RegressionId INT64 NOT NULL,
  Branch STRING(256) NOT NULL,
  Platform STRING(128) NOT NULL,
  Target STRING(128) NOT NULL,
  Kind STRING(32) NOT NULL,
  FirstMajor INT64 NOT NULL,
  FirstMinor INT64 NOT NULL,
  FirstPatch INT64 NOT NULL,
  LastMajor INT64,
  LastMinor INT64,
  LastPatch INT64,
  StartChanges JSON,
  FixChanges JSON,
  AffectedReleases JSON,
  WrittenAt TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true)
) PRIMARY KEY (
  RegressionId, Branch, Platform, Target, Kind,
  FirstMajor, FirstMinor, FirstPatch
), INTERLEAVE IN PARENT FirmwareRegressions ON DELETE CASCADE;

-- Lookup by target for downstream tools (firmware-filter, cros-fw-provision,
-- CQ firmware pinning checks, auto-qual).
CREATE INDEX FoundInstancesByTarget
  ON FoundInstances(Platform, Target, Kind, Branch)
  STORING (LastMajor, LastMinor, LastPatch);

-- Flattened view of affected firmware version ranges paired with their bug and
-- enforcement metadata (auto_qual.BadFirmwareRecord), consumed at runtime by
-- firmware-filter, cros-fw-provision, and CQ firmware pinning checks.
CREATE VIEW BadFirmwareRecords SQL SECURITY INVOKER AS
SELECT
  f.RegressionId, r.PrimaryIssueId, r.ImpactSummary, r.Enforcement,
  f.Platform, f.Target, f.Kind, f.Branch,
  f.FirstMajor, f.FirstMinor, f.FirstPatch,
  f.LastMajor, f.LastMinor, f.LastPatch
FROM FoundInstances AS f
JOIN FirmwareRegressions AS r ON r.RegressionId = f.RegressionId;

-- One row per detected bad firmware pin (Enforcement in 'BLOCK_FLASH',
-- 'BLOCK_TEST', 'BLOCK_RELEASE', 'WARN_RELEASE', or legacy 'BLOCK'/'WARN')
-- recorded by fw-bugs so each (RegressionId, Model) files at most one
-- Buganizer issue and only comments when a new (Source, Slot, Version) pin
-- appears.
CREATE TABLE PinnedFirmwareAlerts (
  RegressionId INT64 NOT NULL,
  -- Lowercase device model name (e.g. 'trulo', 'trulo_lite_ish').
  Model STRING(128) NOT NULL,
  -- Pinned-config repo source: 'firmware-config', 'boxster', or
  -- 'android-desktop'.
  Source STRING(64) NOT NULL,
  -- Pinned firmware image and region: 'ap-ro', 'ap-rw', 'ec-ro', or 'ec-rw'.
  Slot STRING(32) NOT NULL,
  -- Dotted three-part pinned firmware version (e.g. '15217.771.148').
  Version STRING(64) NOT NULL,
  -- Lowercase board / platform name (e.g. 'nissa').
  Platform STRING(128) NOT NULL,
  -- Matched firmware build target name from FoundInstances (e.g. 'trulo').
  Target STRING(128) NOT NULL,
  -- Repo-relative path to the config file where the bad pin was found.
  ConfigPath STRING(MAX),
  -- Buganizer issue ID filed for this (RegressionId, Model).
  IssueId INT64 NOT NULL,
  WrittenAt TIMESTAMP NOT NULL OPTIONS (allow_commit_timestamp = true)
) PRIMARY KEY (RegressionId, Model, Source, Slot, Version),
  INTERLEAVE IN PARENT FirmwareRegressions ON DELETE CASCADE;
