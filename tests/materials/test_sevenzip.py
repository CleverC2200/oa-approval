import json
from pathlib import Path
import shutil
import subprocess
from zipfile import ZipFile

import pytest

from apps.oa.materials import archives, cli


pytestmark = pytest.mark.skipif(not shutil.which('7zz'), reason='requires 7zz')


def pack(root, *options):
    path = root / 'proof.7Z'
    subprocess.run(['7zz', 'a', *options, str(path), '资料'], cwd=root, check=True, capture_output=True)
    return path


def prepare(path, output, capsys, expected):
    assert cli.main(['prepare', '--file', str(path), '--output-dir', str(output)]) == expected
    return json.loads(Path(json.loads(capsys.readouterr().out)['material_file']).read_text())


def test_sevenzip_preserves_sources_and_nested_paths(tmp_path, capsys):
    folder = tmp_path / '资料'
    folder.mkdir()
    body = b'<amount>73.12</amount>'
    (folder / 'a.xml').write_bytes(body)
    with ZipFile(folder / 'inner.zip', 'w') as nested:
        nested.writestr('b.xml', body)
    path = pack(tmp_path)
    original = path.read_bytes()
    for archive in (path, tmp_path / 'outer.zip'):
        prefix = ''
        if archive != path:
            with ZipFile(archive, 'w') as outer:
                outer.write(path, path.name)
            prefix = path.name + '::'
        material = prepare(archive, tmp_path / archive.stem, capsys, 0)
        resource, = material['resources']
        assert {x['archive_path'] for x in resource['extracted_files']} == {
            prefix + '资料/a.xml', prefix + '资料/inner.zip::b.xml'}
        texts = material['prepared']['structured_contents']
        assert len(texts) == 2
        assert all(x['parent_resource_id'] == resource['resource_id'] for x in texts)
        assert all(Path(x['path']).read_bytes() == body for x in resource['extracted_files'])
    assert original == path.read_bytes()


@pytest.mark.parametrize('case', ['encrypted', 'link', 'corrupt', 'size', 'depth', 'deadline', 'count', 'missing', 'collision'])
def test_sevenzip_refuses_incomplete_or_unsafe_material(tmp_path, capsys, monkeypatch, case):
    folder = tmp_path / '资料'
    folder.mkdir()
    (folder / 'a.xml').write_bytes(b'<item/>')
    options = []
    if case == 'link':
        (folder / 'link.xml').symlink_to('a.xml')
        options.append('-snl')
    if case == 'encrypted':
        options.append('-ppassword')
    if case == 'collision':
        (folder / 'A.xml').write_bytes(b'<item/>')
        if len(list(folder.iterdir())) == 1:
            pytest.skip('case insensitive filesystem')
    if case == 'depth':
        with ZipFile(folder / 'nested.zip', 'w') as nested:
            nested.writestr('item.xml', b'<item/>')
        monkeypatch.setattr(archives, 'ARCHIVE_MAX_DEPTH', 1)
    path = pack(tmp_path, *options)
    if case == 'count':
        monkeypatch.setattr(archives, 'ARCHIVE_MAX_FILES', 0)
    if case == 'deadline':
        monkeypatch.setattr(archives, 'ARCHIVE_EXTRACT_TIMEOUT_SEC', 0)
    if case == 'size':
        monkeypatch.setattr(archives, 'ARCHIVE_MAX_FILE_BYTES', 3)
    if case == 'missing':
        monkeypatch.setenv('PATH', '')
    if case == 'corrupt':
        path.write_bytes(path.read_bytes()[:-5])
    material = prepare(path, tmp_path / 'out', capsys, 1)
    assert material['status'] == 'failed'
    assert material['diagnostics'][0]['stage'] == 'archive_expand'
    assert path.is_file()


@pytest.mark.parametrize('name', ['../escape.xml', '/escape.xml', 'C:/escape.xml'])
def test_sevenzip_rejects_unsafe_member_paths(tmp_path, monkeypatch, name):
    listing = f'Path = {name}\nSize = 1\nAttributes = A\nEncrypted = -\nCRC = ABCD1234\n'
    monkeypatch.setattr(archives, '_archive_listing', lambda command, deadline: listing)
    resource = {'id': 'proof', 'name': 'proof.7z'}
    item = {'resource_id': 'proof', 'path': str(tmp_path / 'proof.7z')}
    failures = archives.expand_attachment_archives([archives.ArchiveAttachment(resource, item, tmp_path, None)])
    assert failures[0].reason == 'sevenzip_path_invalid'
    assert 'extracted_files' not in item
