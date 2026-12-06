# License: GPLv3

"""Smoke-test a built CLI bundle in an empty configuration and library."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def check(condition, error):
    if not condition:
        raise SystemExit(error)


def smoke_test(launcher):
    executable_dir = launcher.resolve().parent
    suffix = launcher.suffix
    with TemporaryDirectory(dir=os.environ.get('CALIBRE_TEMP_DIR')) as tmp:
        root = Path(tmp)
        library = root / 'db'
        env = os.environ.copy()
        for key in ('CALIBRE_DEVELOP_FROM', 'CALIBRE_OVERRIDE_DATABASE_PATH', 'CALIBRE_PORTABLE_BUILD', 'CALIBRE_WORKER_TEMP_DIR'):
            env.pop(key, None)
        env['CALIBRE_CONFIG_DIRECTORY'] = str(root / 'config')
        env['CALIBRE_TEMP_DIR'] = tmp
        env['CALIBRE_OVERRIDE_LANG'] = 'en'

        def run(program, *args, expected=True):
            cmd = [str(executable_dir / (program + suffix)), *map(str, args)]
            print(' '.join(cmd), flush=True)
            ret = subprocess.run(cmd, cwd=root, env=env, capture_output=True)
            output = ret.stdout + ret.stderr
            print(output.decode('utf-8', errors='replace'), end='', flush=True)
            check((ret.returncode == 0) == expected, f'Unexpected exit status {ret.returncode}: {program}')
            return output

        run(
            'calibre-debug', '-c',
            'from importlib.util import find_spec; from calibre.constants import cli_only; '
            'assert cli_only and find_spec("qt") is None and find_spec("PyQt6") is None',
        )
        source = root / 'book.txt'
        source.write_text('A book for the CLI smoke test.\n', encoding='utf-8')
        epub = root / 'book.epub'
        cover = root / 'cover.jpg'
        run('ebook-convert', source, epub, '--title', 'CLI Original', '--authors', 'Test Author')
        with ZipFile(epub) as zf:
            check(zf.read('mimetype') == b'application/epub+zip', 'Invalid EPUB output')
        run('ebook-meta', epub, '--get-cover', cover)
        original = cover.read_bytes()
        check(original.startswith(b'\xff\xd8'), 'Missing generated JPEG cover')
        run('calibre-debug', '-c', 'from PIL import Image; Image.new("RGB", (150, 250), "red").save("replacement.png")')
        run('calibredb', 'add', '--with-library', library, epub)
        run('calibredb', 'set_metadata', '--with-library', library, '1', '--field', 'title:CLI Updated', '--field', f'cover:{root / "replacement.png"}')
        metadata = run('calibredb', 'show_metadata', '--with-library', library, '1')
        check(b'CLI Updated' in metadata and b'Test Author' in metadata, 'Library metadata did not persist')
        exported = root / 'export'
        run('calibredb', 'export', '--with-library', library, '--to-dir', exported, '1')
        check(any(exported.rglob('*.epub')), 'The export is missing its EPUB')
        exported_cover = next(exported.rglob('*.jpg'), None)
        check(exported_cover is not None, 'The export is missing its cover')
        saved = exported_cover.read_bytes()
        check(saved.startswith(b'\xff\xd8') and saved != original, 'Replacement cover was not written as JPEG')
        run('ebook-convert', epub, root / 'book.azw3')

        pdf = root / 'book.pdf'
        if shutil.which('weasyprint' + suffix):
            run('ebook-convert', epub, pdf)
            check(pdf.read_bytes().startswith(b'%PDF-'), 'Invalid PDF output')
        else:
            output = run('ebook-convert', epub, pdf, expected=False)
            check(b'WeasyPrint' in output and not pdf.exists(), 'Missing PDF renderer diagnostic')


if __name__ == '__main__':
    smoke_test(Path(sys.argv[1]))
