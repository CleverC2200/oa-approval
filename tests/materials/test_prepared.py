from __future__ import annotations

from apps.oa.materials.formats import prepare_materials
from apps.oa.materials.prepared import read_prepared

import pytest


def test_preparation_failure_identifies_the_failed_resource(tmp_path):
    source = tmp_path / 'invalid.xlsx'
    source.write_bytes(b'not a workbook')
    with pytest.raises(RuntimeError, match='attachment_content_incomplete') as captured:
        prepare_materials([{'resource_id': 'workbook', 'path': str(source)}], out_dir=tmp_path / 'prepared')
    diagnostic, = captured.value.diagnostics
    elapsed_ms = diagnostic.pop('elapsed_ms')
    assert elapsed_ms >= 0
    assert diagnostic == {'stage': 'preparation', 'reason': 'spreadsheet_failed',
                          'attachment_ref': 'workbook', 'exception_type': 'BadZipFile'}


def test_prepared_projection_preserves_identity_without_sharing_mutable_records(tmp_path):
    import fitz

    source = tmp_path / 'receipt.pdf'
    with fitz.open() as document:
        document.new_page().insert_text((20, 20), 'Original total 25.00')
        document.save(source)
    result = prepare_materials([
        {'resource_id': 'receipt', 'name': 'receipt.pdf', 'path': str(source)},
    ], out_dir=tmp_path / 'prepared')
    first = result.to_record()
    first['images'][0]['resource_id'] = 'changed'
    first['structured_contents'][0]['key_text'].append('changed')
    second = result.to_record()
    assert second['images'][0]['resource_id'] == 'receipt'
    assert second['structured_contents'][0]['key_text'] == ['P1: Original total 25.00']
    coverage = result.coverage('receipt')
    assert coverage.manifest_count == 1
    assert coverage.direct_image_count == coverage.related_image_count == 1
    assert coverage.declared_page_count == 1
    assert coverage.direct_source_sha256 is not None


def test_legacy_prepared_roundtrip_retains_unknown_fields_and_flat_order():
    record = {
        'extension': {'version': 7},
        'images': [{'resource_id': 'second', 'extension': ['keep']}, {'resource_id': 'first'}],
        'manifest': [],
        'structured_contents': [{'resource_id': 'second', 'text': 'Original 001.00'}],
    }
    result = read_prepared(record)
    record['extension']['version'] = 8
    assert result.to_record() == {
        'extension': {'version': 7},
        'images': [{'resource_id': 'second', 'extension': ['keep']}, {'resource_id': 'first'}],
        'manifest': [],
        'structured_contents': [{'resource_id': 'second', 'text': 'Original 001.00'}],
    }
    text_only = {'structured_contents': [{'resource_id': 'text', 'text': 'Original 001.00'}]}
    assert read_prepared(text_only, reading='local').to_record() == text_only


@pytest.mark.parametrize('second_digest', [None, 'bad', 'b' * 64])
def test_direct_coverage_never_filters_missing_invalid_or_conflicting_source_hashes(second_digest):
    result = read_prepared({
        'manifest': [{'resource_id': 'receipt', 'status': 'pdf_rendered', 'page_count': 2, 'image_count': 2}],
        'images': [
            {'resource_id': 'receipt', 'source_content_sha256': 'a' * 64},
            {'resource_id': 'receipt', 'source_content_sha256': second_digest},
            {'resource_id': 'child', 'parent_resource_id': 'receipt', 'source_content_sha256': 'a' * 64},
        ],
    })
    coverage = result.coverage('receipt')
    assert coverage.direct_image_count == 2
    assert coverage.related_image_count == 3
    assert coverage.direct_source_sha256 is None


def test_archive_docx_keeps_local_child_identity_and_existing_outer_parent(tmp_path):
    import zipfile
    from io import BytesIO
    from PIL import Image

    image = BytesIO()
    Image.new('RGB', (2, 2), 'white').save(image, format='PNG')
    source = tmp_path / 'contract.docx'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('word/document.xml', '<document><body/></document>')
        archive.writestr('word/media/image1.png', image.getvalue())
    prepared = prepare_materials([{
        'resource_id': 'archive', 'name': 'archive.zip', 'extracted_files': [{
            'resource_id': 'archive::2', 'parent_resource_id': 'archive',
            'name': 'contract.docx', 'path': str(source),
        }],
    }], out_dir=tmp_path / 'prepared').to_record()
    page = prepared['images'][0]
    assert (page['resource_id'], page['parent_resource_id'], page['name']) == (
        'archive::2::docx_media::1', 'archive', 'contract.docx::word/media/image1.png',
    )
    assert prepared['structured_contents'][0]['resource_id'] == 'archive::2'
    assert prepared['structured_contents'][0]['parent_resource_id'] == 'archive'
    assert [item['resource_id'] for item in prepared['manifest']] == ['archive']
    assert 'parent_resource_id' not in prepared['manifest'][0]


def test_office_owner_file_requires_corresponding_workbook_and_preserves_original(tmp_path):
    import openpyxl

    workbook = tmp_path / 'costs.xlsx'
    openpyxl.Workbook().save(workbook)
    owner = tmp_path / '~$costs.xlsx'
    original = b'\x05owner' + b'\x00' * 159
    owner.write_bytes(original)
    prepared = prepare_materials([{'resource_id': 'owner', 'path': str(owner)}], out_dir=tmp_path / 'prepared').to_record()
    assert prepared['structured_contents'][0]['document_type'] == 'office_owner_file'
    assert prepared['manifest'][0]['reason'] == 'office_owner_file'
    assert owner.read_bytes() == original
    workbook.unlink()
    with pytest.raises(RuntimeError, match='attachment_content_incomplete'):
        prepare_materials([{'resource_id': 'owner', 'path': str(owner)}], out_dir=tmp_path / 'unpaired')


def test_owner_file_pairing_is_not_reused_across_resources_or_plain_zip(tmp_path):
    import openpyxl
    import zipfile

    paired = tmp_path / 'paired'
    paired.mkdir()
    workbook = paired / 'costs.xlsx'
    openpyxl.Workbook().save(workbook)
    original = b'\x05owner' + b'\x00' * 159
    owner = paired / '~$costs.xlsx'
    owner.write_bytes(original)
    unpaired = tmp_path / '~$costs.xlsx'
    unpaired.write_bytes(original)
    with pytest.raises(RuntimeError, match='attachment_content_incomplete') as captured:
        prepare_materials([{'resource_id': 'paired', 'path': str(owner)},
                           {'resource_id': 'unpaired', 'path': str(unpaired)}], out_dir=tmp_path / 'prepared')
    assert captured.value.diagnostics[0]['attachment_ref'] == 'unpaired'
    with zipfile.ZipFile(workbook, 'w') as archive:
        archive.writestr('ordinary.txt', 'not a workbook')
    with pytest.raises(RuntimeError, match='attachment_content_incomplete'):
        prepare_materials([{'resource_id': 'owner', 'path': str(owner)}], out_dir=tmp_path / 'plain-zip')


@pytest.mark.parametrize('case', ['paired', 'invalid', 'missing', 'ambiguous', 'broken', 'other_directory'])
def test_word_owner_requires_valid_record_and_unique_readable_archive_sibling(tmp_path, case):
    import zipfile

    owner = tmp_path / '~$行程.docx'
    record = (b'\x04' + '测试'.encode('gbk')).ljust(54, b'\0') + (b'\x02\0' + '测试'.encode('utf-16le')).ljust(108, b'\0')
    owner.write_bytes(record if case != 'invalid' else record[:-1] + b'x')
    children = [{'resource_id': 'a::1', 'parent_resource_id': 'a', 'path': str(owner)}]
    for index, prefix in enumerate(['费用报销', '其他说明'] if case == 'ambiguous' else ['费用报销'], 2):
        document = tmp_path / (prefix + '行程.docx')
        if case == 'other_directory':
            document = tmp_path / 'other' / document.name
            document.parent.mkdir()
        with zipfile.ZipFile(document, 'w') as archive:
            if case != 'broken':
                archive.writestr('word/document.xml', '<document><body><p><t>receipt</t></p></body></document>')
        if case != 'missing':
            children.append({'resource_id': f'a::{index}', 'parent_resource_id': 'a', 'path': str(document)})
    archive_item = {'resource_id': 'a', 'extracted_files': children}
    if case != 'paired':
        with pytest.raises(RuntimeError, match='attachment_content_incomplete'):
            prepare_materials([archive_item], out_dir=tmp_path / 'prepared')
        return
    lock, body = prepare_materials([archive_item], out_dir=tmp_path / 'prepared').to_record()['structured_contents']
    assert (lock['document_type'], lock['resource_id'], lock['parent_resource_id']) == ('office_owner_file', 'a::1', 'a')
    assert body['resource_id'] == 'a::2' and body['key_text'] == ['receipt']
    assert owner.read_bytes() == record
