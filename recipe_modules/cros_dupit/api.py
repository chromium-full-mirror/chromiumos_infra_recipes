# Copyright 2019 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""API for DupIt script. See the design of this recipe in go/cros-dupit."""

from recipe_engine import recipe_api


class DupItApi(recipe_api.RecipeApi):
  """A module for the DupIt script."""

  def configure(
      self,
      rsync_mirror_address,
      rsync_mirror_rate_limit,
      gs_distfiles_uri,
      gs_topdir_backfill=False,
  ):
    """Configure the DupIt script module.

    Args:
      * rsync_mirror_address: the rsync mirror address that contains Gentoo
        distfiles.
      * rsync_mirror_rate_limit: the rate limit of syncing from public mirror.
      * gs_distfiles_uri: the Google cloud storage URI which stores all
        Gentoo distfiles.
      * gs_topdir_backfill: enable a workaround for Gentoo distfiles. See
        b/302226413 for more information.
    """
    assert (rsync_mirror_address.endswith('distfiles') or
            rsync_mirror_address.endswith('distfiles/'))
    self._rsync_mirror_address = rsync_mirror_address
    self._rsync_mirror_rate_limit = rsync_mirror_rate_limit
    self._gs_distfiles_uri = gs_distfiles_uri
    self._tmp_distfile_lists_path = self.m.path.mkdtemp('distfile_lists')
    self._tmp_distfiles_path = self.m.path.mkdtemp('distfiles')
    self._gs_topdir_backfill = gs_topdir_backfill

  def _get_list_of_gs_distfiles(self):
    """Get relative, sorted list of distfile paths from Google Storage bucket"""

    # Get list of distfiles stored in gs, write to file.
    gs_distfile_list_path = self._tmp_distfile_lists_path / 'gs.txt'
    gsutil_ls_cmd = [
        'ls',
        '-r',
        self.m.path.join(self.gs_distfiles_uri, '**'),
    ]
    gsutil_ls_name = 'list distfiles in %s' % self.gs_distfiles_uri
    gsutil_ls_stdout = self.m.raw_io.output_text(leak_to=gs_distfile_list_path)
    self.m.gsutil(cmd=gsutil_ls_cmd, infra_step=True, name=gsutil_ls_name,
                  stdout=gsutil_ls_stdout)

    # Remove gs://... prefix (leaving relative path).
    # Before:
    #   gs://chromeos-mirror/gentoo/distfiles/path/to/distfile1.tar.gz
    #   gs://chromeos-mirror/gentoo/distfiles/path/to/distfile2.tar.gz
    #   ...
    # After:
    #   path/to/distfile1.tar.gz
    #   path/to/distfile2.tar.gz
    #   ...
    gs_distfile_relative_list_path = self._tmp_distfile_lists_path.joinpath(
        'gs_relative.txt')
    cut_cmd = [
        'cut',
        '-c%d-' % (len(self.m.path.join(self.gs_distfiles_uri, '')) + 1),
        gs_distfile_list_path,
    ]
    cut_name = 'remove gs://... prefix'
    cut_stdout = self.m.raw_io.output_text(
        leak_to=gs_distfile_relative_list_path,
        name=self.m.path.basename(gs_distfile_relative_list_path))
    self.m.step(cmd=cut_cmd, name=cut_name, stdout=cut_stdout)

    # Ensure the list is sorted (for diffing).
    gs_distfile_relative_sorted_list_path = self._tmp_distfile_lists_path.joinpath(
        'gs_relative_sorted.txt')
    sort_cmd = [
        'sort',
        gs_distfile_relative_list_path,
    ]
    sort_name = 'sort gs distfiles'
    sort_stdout = self.m.raw_io.output_text(
        leak_to=gs_distfile_relative_sorted_list_path,
        name=self.m.path.basename(gs_distfile_relative_sorted_list_path),
        add_output_log=True)
    self.m.step(cmd=sort_cmd, name=sort_name, stdout=sort_stdout)

    return gs_distfile_relative_sorted_list_path

  def _get_list_of_gentoo_distfiles(self):
    """Get relative, sorted list of distfile paths from Gentoo"""

    # Get list of gentoo distfiles, write to file.
    gentoo_distfile_list_path = self._tmp_distfile_lists_path / 'gentoo.txt'
    rsync_list_cmd = [
        'rsync',
        # List files.
        '--list-only',
        # Just to be safe.
        '--no-motd',
        # Recursively.
        '--recursive',
        # Symlinks are copied as symlinks.
        '--links',
        # Ignore symlinks that points to files outside of the root directory.
        '--safe-links',
        # Add a timeout of 6 hours.
        '--timeout=%d' % (6 * 60 * 60),
        self.m.path.join(self.rsync_mirror_address, '**'),
    ]
    rsync_list_stdout = self.m.raw_io.output(
        leak_to=gentoo_distfile_list_path,
        name=self.m.path.basename(gentoo_distfile_list_path),
        add_output_log=True)
    rsync_list_name = 'list distfiles in %s' % self.rsync_mirror_address
    self.m.step(cmd=rsync_list_cmd, infra_step=True, name=rsync_list_name,
                stdout=rsync_list_stdout)

    # Remove perms/size/date prefix, and exclude dirs (i.e 00/, f2/, etc.).
    # Before:
    #   drwxr-xr-x 3,534,848 2019/12/19 08:54:29 f2
    #   lrwxrwxrwx        16 2019/12/15 13:53:37 foo.tar.gz -> f2/foo.tar.gz
    #   -rw-r--r-- 9,725,331 2018/02/25 01:22:12 bar.zip
    #   ...
    # After:
    #   foo.tar.gz
    #   bar.zip
    #   ...
    gentoo_distfile_relative_list_path = self._tmp_distfile_lists_path.joinpath(
        'gentoo_relative.txt')
    awk_cmd = [
        'awk',
        'match($1, /^[^d]/) { print $5 }',
        gentoo_distfile_list_path,
    ]
    awk_name = 'remove perms/size/timestamp prefix'
    awk_stdout = self.m.raw_io.output(
        leak_to=gentoo_distfile_relative_list_path,
        name=self.m.path.basename(gentoo_distfile_relative_list_path),
        add_output_log=True)
    self.m.step(cmd=awk_cmd, name=awk_name, stdout=awk_stdout)

    # Sort the file for diffing.
    gentoo_distfile_relative_sorted_list_path = (
        self._tmp_distfile_lists_path / 'gentoo_relative_sorted.txt')
    sort_cmd = [
        'sort',
        gentoo_distfile_relative_list_path,
    ]
    sort_name = 'sort gentoo distfiles'
    sort_stdout = self.m.raw_io.output_text(
        leak_to=gentoo_distfile_relative_sorted_list_path,
        name=self.m.path.basename(gentoo_distfile_relative_sorted_list_path),
        add_output_log=True)
    self.m.step(cmd=sort_cmd, name=sort_name, stdout=sort_stdout)

    return gentoo_distfile_relative_sorted_list_path

  def _backfill_gs_topdir(self, distfiles):
    """Populate the topdir of the gs bucket.

    Gentoo has migrated to GLEP-0075 which only creates subdirs now of files
    rather than duplicating them in the topdir.  Since our builders still look
    for files in the topdir, we need to backfill.  http://b/302226413

    Args:
      * distfiles: List of files in the bucket.
    """
    # The distfiles text file will contain a relative list of files in the GS
    # bucket like:
    #   foo.tar.gz
    #   ad/1.tar.gz

    with self.m.step.nest('backfill gs distfiles topdir'):
      # Extract the set of files that exist in the distfiles/ topdir now.  e.g.
      #   foo.tar.gz
      topfiles_txt = self._tmp_distfile_lists_path / 'gs_topfiles.txt'
      topfiles_cmd = [
          'grep',
          '-v',
          '/',
          distfiles,
      ]
      topfiles_name = 'get list of files in topdir'
      topfiles_stdout = self.m.raw_io.output(
          leak_to=topfiles_txt, name=self.m.path.basename(topfiles_txt),
          add_output_log=True)
      self.m.step(cmd=topfiles_cmd, name=topfiles_name, stdout=topfiles_stdout)

      # Extract the set of files that exist in GLEP-0075 subdirs.  Ignore the
      # rest as we only care about the Gentoo mirror behavior.  e.g.
      #   ad/1.tar.gz
      subfiles_txt = self._tmp_distfile_lists_path / 'gs_subfiles.txt'
      subfiles_cmd = [
          'grep',
          '-E',
          '^[0-9a-f]{2}/[^/]+$',
          distfiles,
      ]
      subfiles_name = 'get list of files in hashed subdirs'
      subfiles_stdout = self.m.raw_io.output(
          leak_to=subfiles_txt, name=self.m.path.basename(subfiles_txt),
          add_output_log=True)
      self.m.step(cmd=subfiles_cmd, name=subfiles_name, stdout=subfiles_stdout)

      # Read the text files into memory so we can do some fast set operations.
      topfiles = self.m.file.read_text('read list of topfiles', topfiles_txt,
                                       test_data='1.tar\n')
      subfiles = self.m.file.read_text('read list of subfiles', subfiles_txt,
                                       test_data='12/2.tar\naa/1.tar\n')

      # Find all the files that exist only in the GLEP-0075 subdirs.  i.e.,
      # all the files that are missing from the distfiles/ topdir.
      topfiles = set(topfiles.splitlines())
      subfiles = subfiles.splitlines()

      missing_subfiles = [
          x for x in subfiles if x.split('/')[-1] not in topfiles
      ]
      srcuris = [
          f'{self.gs_distfiles_uri.rstrip("/")}/{x}' for x in missing_subfiles
      ]
      if srcuris:
        # If we found files that only exist in subdirs, copy them to the topdir.
        # e.g. gsutil cp gs://.../distfiles/ad/1.tar.gz gs://.../distfiles/
        self.m.gsutil(cmd=['cp', '-n', *srcuris, self.gs_distfiles_uri],
                      name='syncing subfiles to topdir')

  def _get_rsync_cmd(self, files_from):
    cmd = [
        'rsync',
        # Make sure we copy files recursively.
        '--recursive',
        # Symlinks are copied as symlinks.
        '--links',
        # Ignore symlinks that points to files outside of the root directory.
        '--safe-links',
        # Preserve files permission.
        '--perms',
        # Preserve modification times.
        '--times',
        # Compress files during transfer to save bandwidth.
        '--compress',
        # Log out file-transfer stats for debugging.
        '--stats',
        # Shows progress during transfer.
        '--progress',
        '--human-readable',
        # Ignore existing because we rsync again to get symlinked distfiles.
        '--ignore-existing',
        # IO timeout of 3 minutes.
        '--timeout=180',
        # Set rate-limit
        '--bwlimit=%s' % self.rsync_mirror_rate_limit,
        '--files-from=%s' % files_from,
        # Ensure trailing slash on mirror address.
        self.m.path.join(self.rsync_mirror_address, ''),
        self.tmp_distfiles_path,
    ]
    return cmd

  def _rsync_new_distfiles_from_gentoo(self):
    """Rsync distfiles that are in Gentoo but not in GS to tmp dir"""

    # Determine distfiles in gentoo that are not in gs (new distfiles).
    gs_distfiles = self._get_list_of_gs_distfiles()
    gentoo_distfiles = self._get_list_of_gentoo_distfiles()
    new_distfiles = self._tmp_distfile_lists_path / 'new.txt'
    comm_cmd = [
        'comm',
        '-13',
        gs_distfiles,
        gentoo_distfiles,
    ]
    comm_name = 'get list of files in gentoo that are not in gs'
    comm_stdout = self.m.raw_io.output(leak_to=new_distfiles,
                                       name=self.m.path.basename(new_distfiles),
                                       add_output_log=True)
    self.m.step(cmd=comm_cmd, name=comm_name, stdout=comm_stdout)

    if self._gs_topdir_backfill:
      self._backfill_gs_topdir(gs_distfiles)

    # Rsync new gentoo distfiles to tmpdir.
    rsync_cmd = self._get_rsync_cmd(new_distfiles)
    rsync_name = 'rsync distfiles from %s' % self.rsync_mirror_address
    self.m.step(cmd=rsync_cmd, infra_step=True, name=rsync_name)

    # For symlinks, ensure we also rsync files they point to.
    # See https://crbug.com/1054836.
    symlinks = self.m.easy.stdout_step('list symlink distfiles', [
        'find',
        self.m.path.join(self.tmp_distfiles_path, ''),
        '-type',
        'l',
        '-ls',
    ]).strip()
    if symlinks:
      stdin = self.m.raw_io.input_text(symlinks)
      new_symlinked = self._tmp_distfile_lists_path / 'new_symlinked.txt'
      stdout = self.m.raw_io.output(leak_to=new_symlinked,
                                    name=self.m.path.basename(new_symlinked),
                                    add_output_log=True)
      cmd = [
          'awk',
          '{ print $NF }',
      ]
      self.m.step(cmd=cmd, name='get list of symlinked distfiles', stdin=stdin,
                  stdout=stdout)

      # (b/273524588) Remove leading `../` from paths. As of rsync 3.1.2 this
      # is no longer allowed since the files being received aren't the same as
      # those in the --files-from list.
      fixed_symlinked = self._tmp_distfile_lists_path.joinpath(
          'fixed_symlinked.txt')
      stdout = self.m.raw_io.output(leak_to=fixed_symlinked,
                                    name=self.m.path.basename(fixed_symlinked),
                                    add_output_log=True)
      cmd = ['sed', '-e', r's#^\(\.\./\)*##g', new_symlinked]
      self.m.step(cmd=cmd, name='make distfiles paths absolute', stdout=stdout)

      rsync_cmd = self._get_rsync_cmd(fixed_symlinked)
      rsync_name = ('ensure symlinked distfiles from %s' %
                    self.rsync_mirror_address)
      self.m.step(cmd=rsync_cmd, infra_step=True, name=rsync_name)

  def _copy_new_distfiles_to_gs(self):
    """Copy new distfiles from tmpdir to gs"""
    with self.m.step.nest('copy new distfiles to gs') as presentation:
      if self.m.file.listdir('list new distfiles', self.tmp_distfiles_path):
        gsutil_cp_cmd = [
            'cp',
            # Recursively copy the files.
            '-r',
            # No clobbering.
            '-n',
            self.m.path.join(self.tmp_distfiles_path, '*'),
            self.m.path.join(self.gs_distfiles_uri, ''),
        ]
        gsutil_cp_name = 'upload new distfiles to %s' % self.gs_distfiles_uri
        self.m.gsutil(cmd=gsutil_cp_cmd, multithreaded=True,
                      name=gsutil_cp_name, parallel_upload=True)
      else:
        presentation.step_text = 'No new distfiles to upload'

  def run(self):
    self._rsync_new_distfiles_from_gentoo()
    self._copy_new_distfiles_to_gs()

  @property
  def rsync_mirror_address(self):
    return self._rsync_mirror_address

  @property
  def rsync_mirror_rate_limit(self):
    return self._rsync_mirror_rate_limit

  @property
  def gs_distfiles_uri(self):
    return self._gs_distfiles_uri

  @property
  def tmp_distfiles_path(self):
    return self._tmp_distfiles_path
