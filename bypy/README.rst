Build the calibre installers, including all dependencies from scratch
=======================================================================

This folder contains code to automate the process of building calibre,
including all its dependencies, from scratch, for all platforms that calibre
supports.

In general, builds proceed in two steps: first build all the dependencies, then
build the calibre installer itself.

Requirements
---------------

Building *must* run on a Linux computer.

First create some empty top level directory and run the following commands::

    git clone https://github.com/kovidgoyal/bypy.git
    git clone https://github.com/kovidgoyal/calibre.git
    cd calibre

Now we need to bootstrap calibre, for which all its Linux build dependencies
must have already been installed (see the `Dependencies
<https://calibre-ebook.com/download_linux>`_ section of the Linux installation
page for details). Once the dependencies are installed, run::

    ./setup.py bootstrap

All building is done inside QEMU VMs. Linux VMs are auto-created as needed,
Windows and macOS VMs must be created manually. Instructions on
creating the VMs are in the bypy repo under :file:`virtual_machine/README.rst`.
Required software for the VMs is listed in :file:`bypy/windows.conf` and
:file:`bypy/macos.conf`.

Linux
-------

To build the Intel and ARM dependencies for calibre, run::

    ./setup.py build_dep linux
    ./setup.py build_dep linux-arm64

The output (after a very long time) will be in :literal:`bypy/b/linux/[32|64]`

Now you can build the calibre Linux tarballs with::

    ./setup.py linux

The output will be in :file:`dist`


macOS
--------------

Name the QEMU VM using ``vm_name`` from :literal:`bypy/macos.conf`.
Make sure all software mentioned in :file:`bypy/macos.conf` is installed.
To build the dependencies for calibre, run::

    ./setup.py build_dep macos

The output (after a very long time) will be in :literal:`bypy/b/macos`.
Now you can build the calibre ``.dmg`` with::

    ./setup.py osx --dont-sign --dont-notarize

The output will be in :file:`dist`


Windows
-------------

Name the QEMU VM using ``vm_name`` from :file:`bypy/windows.conf`.
Make sure all software mentioned in :file:`bypy/windows.conf` is installed.

To build the dependencies for calibre, run::

    ./setup.py build_dep windows

The output (after a very long time) will be in :literal:`bypy/b/windows/64`.
Now you can build the calibre Windows installers with::

    ./setup.py win64 --dont-sign

The output will be in :file:`dist`

To build for Windows on ARM, use a separate ARM64 Windows VM, specified by the
``windows_arm64`` key in :file:`bypy/virtual-machines.conf`, with the ARM64
build tools installed, as described in :file:`bypy/windows.conf`. Then run::

    ./setup.py build_dep windows-arm64
    ./setup.py winarm64 --dont-sign

The dependencies will be in :literal:`bypy/b/windows/arm64`. Only the
``.msi`` installer is built for ARM64, there is no portable build.

CLI-only packages
-----------------

Use the same build host, VMs and dependency setup described above. Add
``--no-qt`` to build a package containing the library, metadata and conversion
commands and the worker launcher. The packaged Python runtime omits Qt and
PyQt. The dependency build still uses the usual bypy dependency set.

For unsigned test builds, run::

    ./setup.py win --no-qt --dont-sign --dont-notarize
    ./setup.py linux --no-qt --dont-sign --dont-notarize
    ./setup.py osx --no-qt --dont-sign --dont-notarize

Windows and Linux each build x64 and ARM64 packages. The macOS disk image
contains a universal CLI app bundle, with commands in ``Contents/MacOS``.
Windows produces ZIP archives. The CLI package names include ``calibre-cli``.

The CLI package uses Pillow for raster covers and thumbnails. Legacy MOBI
SVG rasterization is available in the standard build. PDF output uses WeasyPrint
70 or later from ``PATH``. It supports paper size, font size and margins and uses
WeasyPrint's ebook layout. The desktop PDF renderer's option set and layout
features are specific to the standard build.

After unpacking, run ``python bypy/cli_smoke.py /path/to/calibre-debug``
(use ``calibre-debug.exe`` on Windows). The test checks EPUB-to-PDF when
WeasyPrint is present and the missing-renderer error otherwise.
