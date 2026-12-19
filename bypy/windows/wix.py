#!/usr/bin/env python
# vim:fileencoding=utf-8
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import os
import shutil
from itertools import count

from bypy.constants import is64bit, is_arm64
from bypy.utils import run

WIX = os.path.join(os.environ['USERPROFILE'], r'.dotnet\tools\wix.exe')
UPGRADE_CODE_X64 = '5DD881FF-756B-4097-9D82-8C0F11D521EA'
UPGRADE_CODE_ARM64 = 'A7E4B219-9D3E-4C12-8F6A-2E7B1C4D9E81'
if is_arm64:
    UPGRADE_CODE = UPGRADE_CODE_ARM64
elif is64bit:
    UPGRADE_CODE = UPGRADE_CODE_X64
else:
    UPGRADE_CODE = 'BEB2A80D-E902-4DAD-ADF9-8BD2DA42CFE1'
# The x64 and ARM64 installers each remove an existing install of the other
OTHER_ARCH_UPGRADE_CODE = UPGRADE_CODE_X64 if is_arm64 else UPGRADE_CODE_ARM64
calibre_constants = globals()['calibre_constants']

j, d, a, b = os.path.join, os.path.dirname, os.path.abspath, os.path.basename


def add_wix_extension(name):
    if not os.path.exists(os.path.expanduser(f'~/.wix/extensions/{name}')):
        run(WIX, 'extension', 'add', '-g', name)


def create_installer(env, compression_level='9'):
    cl = int(compression_level)
    if cl > 4:
        dcl = 'high'
    else:
        dcl = {1: 'none', 2: 'low', 3: 'medium', 4: 'mszip'}[cl]
    if os.path.exists(env.installer_dir):
        shutil.rmtree(env.installer_dir)
    os.makedirs(env.installer_dir)

    with open(j(d(__file__), 'wix-template.xml'), 'rb') as f:
        template = f.read().decode('utf-8')

    cmd = [WIX, '--version']
    WIXVERSION = run(*cmd, get_output=True).decode('utf-8').split('.')[0]
    if int(WIXVERSION) >= 5:
        # Virtual Symbol "WixUISupportPerUser" needs to be overridden in WIX V5 https://wixtoolset.org/docs/fivefour/
        template = template.replace('WixUISupportPerUser', 'override WixUISupportPerUser')

    if is_arm64:
        x64_label, wix_util_ca, installer_version = ' ARM64', 'Wix4UtilCA_A64', '500'
    else:
        x64_label = ' 64bit' if is64bit else ''
        wix_util_ca, installer_version = 'Wix4UtilCA_X86', '300'
    # The AddToPath component uses the key path of the x64 installer for both
    # x64 and ARM64 so that it has the same GUID in both. The ARM64 installer
    # also contains the AddToPath component of the 9.21 ARM64 installer, which
    # used an ARM64 specific key path, so that upgrading from it does not remove
    # calibre from PATH.
    add_to_path_key_suffix = ' 64bit' if is64bit else ''
    legacy_add_to_path_component = ''
    if is_arm64:
        legacy_add_to_path_component = (
            '        <Component Id="LegacyArm64AddToPath" Feature="FAddToPath">\n'
            '            <RegistryValue Root="HKCU" Key="Software\\Microsoft\\{app} ARM64" Name="system_path_updated"'
            ' Type="integer" Value="1" KeyPath="yes" />\n'
            '        </Component>'
        ).format(app=calibre_constants['appname'])
    arch_launch_condition = ''
    if is64bit:
        if is_arm64:
            native_arch, this_cpu, other_cpu = 'ARM64', 'ARM64', 'an Intel/AMD (x64)'
        else:
            native_arch, this_cpu, other_cpu = 'AMD64', 'Intel/AMD (x64)', 'an ARM64'
        msg = (
            f'This {calibre_constants["appname"]} installer is for {this_cpu} computers, but your computer has {other_cpu} processor.'
            ' Please download the correct installer for your computer from https://calibre-ebook.com/download_windows'
        )
        arch_launch_condition = (
            f'<Launch Condition="Installed OR NOT NATIVEPROCESSORARCH OR NATIVEPROCESSORARCH ~= &quot;{native_arch}&quot;" Message="{msg}" />'
        )

    components, smap = get_components_from_files(env)
    wxs = template.format(
        app=calibre_constants['appname'],
        version=calibre_constants['version'],
        upgrade_code=UPGRADE_CODE,
        other_arch_upgrade_code=OTHER_ARCH_UPGRADE_CODE,
        x64=x64_label,
        wix_util_ca=wix_util_ca,
        installer_version=installer_version,
        arch_launch_condition=arch_launch_condition,
        add_to_path_key_suffix=add_to_path_key_suffix,
        legacy_add_to_path_component=legacy_add_to_path_component,
        compression=dcl,
        app_components=components,
        main_app_uid=calibre_constants['MAIN_APP_UID'],
        viewer_app_uid=calibre_constants['VIEWER_APP_UID'],
        editor_app_uid=calibre_constants['EDITOR_APP_UID'],
        exe_map=smap,
        main_icon=j(env.src_root, 'icons', 'library.ico'),
        viewer_icon=j(env.src_root, 'icons', 'viewer.ico'),
        editor_icon=j(env.src_root, 'icons', 'ebook-edit.ico'),
        web_icon=j(env.src_root, 'icons', 'web.ico'),
        license=j(env.src_root, 'LICENSE.rtf'),
        banner=j(env.src_root, 'icons', 'wix-banner.bmp'),
        dialog=j(env.src_root, 'icons', 'wix-dialog.bmp'),
    )
    with open(j(d(__file__), 'en-us.xml'), 'rb') as f:
        template = f.read().decode('utf-8')
    enus = template.format(app=calibre_constants['appname'])

    enusf = j(env.installer_dir, 'en-us.wxl')
    wxsf = j(env.installer_dir, calibre_constants['appname'] + '.wxs')
    with open(wxsf, 'wb') as f:
        f.write(wxs.encode('utf-8'))
    with open(enusf, 'wb') as f:
        f.write(enus.encode('utf-8'))
    arch = 'arm64' if is_arm64 else ('x64' if is64bit else 'x86')
    arch_suffix = '-arm64' if is_arm64 else ('-64bit' if is64bit else '')
    installer = j(env.dist, '%s%s-%s.msi' % (calibre_constants['appname'], arch_suffix, calibre_constants['version']))
    add_wix_extension('WixToolset.Util.wixext')
    add_wix_extension( 'WixToolset.UI.wixext')
    cmd = [WIX, 'build', '-arch', arch, '-culture', 'en-us', '-loc', enusf, '-dcl', dcl,
           '-ext', 'WixToolset.Util.wixext', '-ext',  'WixToolset.UI.wixext', '-o', installer, wxsf]
    run(*cmd)
    pdb = installer.rpartition('.')[0] + '.wixpdb'
    os.remove(pdb)


def get_components_from_files(env):

    file_idc = count()
    file_id_map = {}

    def process_dir(path):
        components = []
        for x in os.listdir(path):
            f = os.path.join(path, x)
            file_id_map[f] = fid = next(file_idc)

            if os.path.isdir(f):
                components.append(
                    '<Directory Id="file_%s" FileSource="%s" Name="%s">' %
                    (file_id_map[f], f, x))
                c = process_dir(f)
                components.extend(c)
                components.append('</Directory>')
            else:
                checksum = 'Checksum="yes"' if x.endswith('.exe') else ''
                c = [
                    ('<Component Id="component_%s" Feature="MainApplication" '
                        'Guid="*">') % (fid,),
                    ('<File Id="file_%s" Source="%s" Name="%s" ReadOnly="yes" '
                        'KeyPath="yes" %s/>') %
                    (fid, f, x, checksum),
                    '</Component>'
                ]
                if x.endswith('.exe') and not x.startswith('pdf'):
                    # Add the executable to app paths so that users can
                    # launch it from the run dialog even if it is not on
                    # the path. See http://msdn.microsoft.com/en-us/library/windows/desktop/ee872121(v=vs.85).aspx
                    c[-1:-1] = [
                        ('<RegistryValue Root="HKLM" '
                            r'Key="SOFTWARE\Microsoft\Windows\CurrentVersion\App '
                            r'Paths\%s" Value="[#file_%d]" Type="string" />' % (x, fid)),
                        ('<RegistryValue Root="HKLM" '
                            r'Key="SOFTWARE\Microsoft\Windows\CurrentVersion\App '
                            r'Paths\{0}" Name="Path" Value="[APPLICATIONFOLDER]" '
                            'Type="string" />'.format(x)),
                    ]
                components.append('\n'.join(c))
        return components

    components = process_dir(a(env.base))
    smap = {}
    for x in calibre_constants['basenames']['gui']:
        smap[x] = 'file_%d' % file_id_map[a(j(env.base, x + '.exe'))]

    return '\t\t\t\t' + '\n\t\t\t\t'.join(components), smap
