from __future__ import annotations

import hashlib
import json
import struct
import zipfile
from pathlib import Path

import fitz
import pytest

from apps.oa.materials.prepare import prepare


def biff(kind, content=b''):
    return struct.pack('<HH', kind, len(content)) + content


def art(kind, content=b'', *, version=0, instance=0):
    return struct.pack('<HHI', version | instance << 4, kind, len(content)) + content


def compound(workbook):
    stream = workbook.ljust(max(4096, (len(workbook) + 511) // 512 * 512), b'\0')
    sectors = len(stream) // 512
    header = bytearray(512)
    header[:8] = bytes.fromhex('d0cf11e0a1b11ae1')
    struct.pack_into('<HHHH', header, 24, 0x3e, 3, 0xfffe, 9)
    struct.pack_into('<H', header, 32, 6)
    struct.pack_into('<IIIIIIIII', header, 40, 0, 1, sectors, 0, 4096, 0xfffffffe, 0, 0xfffffffe, 0)
    struct.pack_into('<109I', header, 76, sectors + 1, *([0xffffffff] * 108))

    def entry(name, kind, first, size, child=0xffffffff):
        item = bytearray(128)
        encoded = (name + '\0').encode('utf-16le')
        item[:len(encoded)] = encoded
        struct.pack_into('<HBBIII', item, 64, len(encoded), kind, 1, 0xffffffff, 0xffffffff, child)
        struct.pack_into('<IQ', item, 116, first, size)
        return bytes(item)

    directory = entry('Root Entry', 5, 0xfffffffe, 0, child=1) + entry('Workbook', 2, 0, len(stream))
    allocation = list(range(1, sectors)) + [0xfffffffe, 0xfffffffe, 0xfffffffd]
    fat = struct.pack('<128I', *allocation, *([0xffffffff] * (128 - len(allocation))))
    return bytes(header) + stream + directory.ljust(512, b'\0') + fat


def filter_records(defect):
    records = b'' if defect == 'no_filter_info' else biff(0x9d, struct.pack('<H', 3 if defect == 'wrong_count' else 2))
    for column in range(2):
        shape = art(0xf00a, struct.pack('<II', 1030 + column, 0xa00), version=2, instance=201)
        property_id = 0x4104 if defect == 'hidden_picture' else 0x00bf
        shape += art(0xf00b, struct.pack('<HI', property_id, 1), version=3, instance=1)
        col = 0 if defect == 'duplicate_anchor' else column
        shape += art(0xf010, struct.pack('<9H', 1, col, 0, 0, 0, col + 1, 0, 1, 0))
        shape += art(0xf011)
        if defect != 'missing_control':
            records += biff(0xec, art(0xf004, shape, version=15))
        kind = 0x19 if defect == 'unknown_object' else 0x14
        flags = 1 if defect == 'user_control' else 0x101
        obj = biff(0x15, struct.pack('<HHH', kind, 6 + column, flags) + bytes(12))
        behavior = 0x0001 if defect == 'ordinary_list' else 0x0301
        data = struct.pack('<10H', 0, 0, 0, behavior, 0, 2, 8, 0, 0, 0)
        if defect == 'unread_list':
            data += b'unknown'
        obj += biff(0x0c, bytes(20)) + biff(0x13, data)
        records += biff(0x5d, obj)
    return records


def legacy_book(path, *, defect=None, continued=False, named=False, shape_metadata=(), filters=False, pictures=True,
                global_records=b''):
    pixels = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
    pixels.clear_with(255)
    png = pixels.tobytes('png')
    image_bytes = b'invalid image' if defect == 'corrupt_image' else png
    blip = art(0xf01a if defect == 'unsupported_blip' else 0xf01e, b'P' * 16 + b'\xff' + image_bytes, instance=0x6e0)
    entry = bytes([6, 6]) + b'P' * 16 + struct.pack('<HIII', 0xff, len(blip), 2, 0) + bytes(4) + blip
    entries = art(0xf007, entry, version=2, instance=6)
    if defect == 'unreferenced_blip':
        entries += art(0xf007, entry, version=2, instance=6)
    store = art(0xf001, entries, version=15, instance=2 if defect == 'unreferenced_blip' else 1)
    drawings = art(0xf000, store, version=15)
    sheets = []
    for index in range(2):
        shape = art(0xf00a, struct.pack('<II', 1025 + index, 0xa00), version=2, instance=75)
        properties = struct.pack('<HI', 0x4104, 2 if defect == 'missing_reference' else 1)
        property_count = 1 + len(shape_metadata)
        properties += b''.join(struct.pack('<HI', identifier, len(value)) for identifier, value in shape_metadata)
        complex_values = b''.join(value for _, value in shape_metadata)
        if named:
            property_count += 1
            if named == 'simple':
                properties += struct.pack('<HI', 0x4105, 0)
            else:
                image_name = 'synthetic.png\0'.encode('utf-16le')
                properties += struct.pack('<HI', 0xc105, len(image_name))
                complex_values += image_name
        shape += art(0xf00b, properties + complex_values, version=3, instance=property_count)
        anchor = struct.pack('<9H', 0, index + 1, 0, index + 2, 0, index + 2, 0, index + 3, 0)
        if defect != 'missing_anchor':
            shape += art(0xf010, anchor)
        shape += art(0xf011)
        if defect == 'unknown_shape_content':
            shape += art(0xf00d, b'unread text')
        drawing = art(0xf002, art(0xf003, art(0xf004, shape, version=15), version=15), version=15)
        if defect == 'truncated_drawing':
            drawing = drawing[:-1]
        obj = struct.pack('<HHHHH', 0x15, 18, 8, index + 1, 0x6011) + bytes(12)
        obj += biff(7, struct.pack('<H', 0xffff))
        obj += biff(8, struct.pack('<H', 2 if defect == 'linked_picture' else 1)) + bytes(4)
        if defect == 'object_without_drawing' and index == 1:
            drawing = b''
        bof = biff(0x809, struct.pack('<HHHHII', 0x600, 0x10, 0xdbb, 0x7cc, 0, 6))
        label = biff(0x204, struct.pack('<HHHHB', 0, 0, 0, 5, 0) + b'value')
        extra = biff({'header_picture': 0x866, 'background_picture': 0xe9}[defect], b'picture') if defect in {'header_picture', 'background_picture'} else b''
        drawing_records = biff(0xec, drawing) if drawing else b''
        if continued:
            drawing_records = biff(0xec, drawing[:23]) + biff(0x3c, drawing[23:])
        controls = filter_records(defect) if filters else b''
        pictures_data = drawing_records + biff(0x5d, obj) if pictures else b''
        sheets.append(bof + label + controls + pictures_data + extra + biff(0xa))
    bof = biff(0x809, struct.pack('<HHHHII', 0x600, 5, 0xdbb, 0x7cc, 0, 6))
    names = ['First', 'Second']
    bounds = [struct.pack('<IBBBB', 0, 0, 0, len(name), 0) + name.encode() for name in names]
    if defect == 'header_footer_store':
        global_records += header_footer_group(extra=store)
    group_records = biff(0xeb, drawings) if pictures else b''
    if continued:
        group_records = biff(0xeb, drawings[:101]) + biff(0x3c, drawings[101:])
    globals_size = len(bof) + sum(4 + len(bound) for bound in bounds) + len(global_records) + len(group_records) + 4
    position = globals_size
    for index, sheet in enumerate(sheets):
        bounds[index] = struct.pack('<I', position) + bounds[index][4:]
        position += len(sheet)
    if defect == 'duplicate_sheet_offset':
        bounds[1] = bounds[0][:4] + bounds[1][4:]
    workbook = (bof + b''.join(biff(0x85, bound) for bound in bounds) + global_records
                + group_records + biff(0xa) + b''.join(sheets))
    path.write_bytes(compound(workbook))
    return png


@pytest.mark.parametrize('pictures', [False, True])
def test_prepare_legacy_auto_filters_preserve_text_and_pictures(tmp_path, pictures):
    source = tmp_path / 'filters.xls'
    png = legacy_book(source, filters=True, pictures=pictures)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    prepared = json.loads(Path(result['material_file']).read_text())['prepared']
    assert 'value' in str(prepared['structured_contents'][0]['key_text'])
    images = prepared['images']
    assert [image['spreadsheet_cell'] for image in images] == (['First!B3', 'Second!C4'] if pictures else [])
    assert all(Path(image['path']).read_bytes() == png and image['resource_id'] == 'local-1' for image in images)


@pytest.mark.parametrize('defect', [
    'ordinary_list', 'user_control', 'unknown_object', 'wrong_count', 'missing_control',
    'no_filter_info', 'unread_list', 'duplicate_anchor', 'hidden_picture', 'missing_reference',
    'object_without_drawing', 'linked_picture', 'unreferenced_blip', 'corrupt_image',
])
def test_prepare_rejects_unverified_controls_and_incomplete_filtered_pictures(tmp_path, defect):
    source = tmp_path / 'invalid.xls'
    legacy_book(source, filters=True, defect=defect)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


@pytest.mark.parametrize('continued', [False, True])
def test_prepare_legacy_multisheet_images_preserves_each_resource_and_parent(tmp_path, monkeypatch, continued):
    source = tmp_path / 'photos.xls'
    png = legacy_book(source, continued=continued)
    original = source.read_bytes()
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'resources': [
        {'resource_id': 'first-book', 'path': str(source), 'parent_resource_id': 'first-archive'},
        {'resource_id': 'second-book', 'path': str(source), 'parent_resource_id': 'second-archive'},
    ]}))
    result = prepare(manifest=manifest, output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    material = json.loads(Path(result['material_file']).read_text())
    images = material['prepared']['images']
    assert len(images) == 4
    for resource, parent in [('first-book', 'first-archive'), ('second-book', 'second-archive')]:
        owned = [image for image in images if image['resource_id'] == resource]
        assert {image['spreadsheet_cell'] for image in owned} == {'First!B3', 'Second!C4'}
        assert all(image['parent_resource_id'] == parent for image in owned)
        assert all(image['source_resource_id'] == resource for image in owned)
        assert all(image['source_content_sha256'] == hashlib.sha256(original).hexdigest() for image in owned)
        assert all(Path(image['path']).read_bytes() == png for image in owned)
    assert source.read_bytes() == original
    assert len(material['prepared']['structured_contents']) == 2
    assert all('value' in str(fact['key_text']) for fact in material['prepared']['structured_contents'])

    from apps.oa.materials import recognize as recognition

    monkeypatch.setenv('OA_REVIEW_API_KEY', 'synthetic-key')
    calls = []

    def post(body, **_options):
        calls.append(body)
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': 'synthetic photo'}}]}

    monkeypatch.setattr(recognition, '_post', post)
    report = recognition.recognize(material_file=Path(result['material_file']), output_dir=tmp_path / 'recognition')
    assert report['status'] == 'complete'
    assert report['coverage'] == 'all_prepared_content'
    assert len(calls) == 1
    pages = [part for part in report['parts'] if part['kind'] == 'image']
    assert {(part['prepared_resource_id'], part['resource_id'], part['spreadsheet_cell']) for part in pages} == {
        ('first-book', 'first-archive', 'First!B3'), ('first-book', 'first-archive', 'Second!C4'),
        ('second-book', 'second-archive', 'First!B3'), ('second-book', 'second-archive', 'Second!C4'),
    }


def test_prepare_rejects_images_without_sheet_ownership(tmp_path):
    source = tmp_path / 'unowned.xls'
    legacy_book(source, defect='unreferenced_blip')
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'
    material = json.loads(Path(result['material_file']).read_text())
    assert material['prepared']['images'] == []


@pytest.mark.parametrize('defect', ['header_picture', 'background_picture'])
def test_prepare_rejects_unread_picture_record_families(tmp_path, defect):
    source = tmp_path / 'unsupported.xls'
    legacy_book(source, defect=defect)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


def header_footer_group(*, extra=b'', flags=2, clusters=2):
    drawing_ids = art(0xf006, struct.pack('<6I', 2048, clusters, 1, 1, 1, 1))
    split_colors = art(0xf11e, bytes(16), instance=4)
    group = art(0xf000, drawing_ids + extra + split_colors, version=15)
    return biff(0x866, struct.pack('<H10xBB', 0x866, flags, 0) + group)


def test_prepare_legacy_workbook_with_header_footer_drawing_metadata(tmp_path):
    source = tmp_path / 'header-footer-metadata.xls'
    png = legacy_book(source, global_records=header_footer_group())
    original = source.read_bytes()

    result = prepare(files=[source], output_dir=tmp_path / 'prepared')

    assert result['status'] == 'complete'
    material = json.loads(Path(result['material_file']).read_text())['prepared']
    assert 'value' in str(material['structured_contents'][0]['key_text'])
    assert [image['spreadsheet_cell'] for image in material['images']] == ['First!B3', 'Second!C4']
    for image in material['images']:
        assert Path(image['path']).read_bytes() == png
        assert image['resource_id'] == 'local-1'
        assert image['source_content_sha256'] == hashlib.sha256(original).hexdigest()
    assert source.read_bytes() == original


@pytest.mark.parametrize(('records', 'defect'), [
    (b'', 'header_footer_store'),
    (header_footer_group(flags=6), None),
    (header_footer_group(clusters=3), None),
    (header_footer_group() * 2, None),
    (header_footer_group() + biff(0x3c, b'extra data'), None),
])
def test_prepare_rejects_unverified_header_footer_drawing_groups(tmp_path, records, defect):
    source = tmp_path / 'unsupported.xls'
    legacy_book(source, global_records=records, defect=defect)

    result = prepare(files=[source], output_dir=tmp_path / 'prepared')

    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


def test_prepare_rejects_linked_picture_objects(tmp_path):
    source = tmp_path / 'linked.xls'
    legacy_book(source, defect='linked_picture')
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


def test_prepare_rejects_ambiguous_sheet_stream_ownership(tmp_path):
    source = tmp_path / 'ambiguous.xls'
    legacy_book(source, defect='duplicate_sheet_offset')
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


@pytest.mark.parametrize('suffix', ['.xlsx', '.xls'])
def test_prepare_ooxml_images_keeps_sheet_and_anchor_despite_suffix(tmp_path, suffix):
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.drawing.image import Image

    pixels = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
    pixels.clear_with(255)
    workbook = Workbook()
    workbook.active.title = 'First'
    workbook.active.add_image(Image(BytesIO(pixels.tobytes('png'))), 'D5')
    workbook.create_sheet('Second').add_image(Image(BytesIO(pixels.tobytes('png'))), 'E6')
    source = tmp_path / ('ooxml' + suffix)
    workbook.save(source)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    material = json.loads(Path(result['material_file']).read_text())
    assert {image['spreadsheet_cell'] for image in material['prepared']['images']} == {'First!D5', 'Second!E6'}


def test_prepare_legacy_workbook_with_a_zipped_theme(tmp_path):
    source = tmp_path / 'with-theme.xls'
    png = legacy_book(source)
    with zipfile.ZipFile(source, 'a') as package:
        package.writestr('[Content_Types].xml', '<Types/>')
        package.writestr('theme/theme/theme1.xml', '<theme/>')
    padding = (-source.stat().st_size) % 512
    with zipfile.ZipFile(source, 'a') as package:
        package.comment = b'\0' * padding
    original = source.read_bytes()

    result = prepare(files=[source], output_dir=tmp_path / 'prepared')

    assert result['status'] == 'complete'
    material = json.loads(Path(result['material_file']).read_text())
    images = material['prepared']['images']
    assert {image['spreadsheet_cell'] for image in images} == {'First!B3', 'Second!C4'}
    assert all(Path(image['path']).read_bytes() == png for image in images)
    assert 'value' in str(material['prepared']['structured_contents'][0]['key_text'])
    assert source.read_bytes() == original


def test_prepare_text_only_legacy_workbook_still_completes(tmp_path):
    source = Path(__file__).parents[1] / 'fixtures' / 'legacy-workbook.xls'
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    assert result['images'] == 0
    assert result['structured_contents'] == 1


def test_prepare_rejects_unread_shape_content(tmp_path):
    source = tmp_path / 'shape.xls'
    legacy_book(source, defect='unknown_shape_content')
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


@pytest.mark.parametrize('defect', [
    'object_without_drawing', 'missing_anchor', 'missing_reference',
    'corrupt_image', 'unsupported_blip', 'truncated_drawing',
])
def test_prepare_rejects_incomplete_or_unsupported_legacy_images(tmp_path, defect):
    source = tmp_path / 'broken.xls'
    legacy_book(source, defect=defect)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'


@pytest.mark.parametrize('named', [True, 'simple'])
def test_prepare_keeps_images_with_picture_name_metadata(tmp_path, named):
    source = tmp_path / 'named.xls'
    legacy_book(source, named=named)
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    assert result['images'] == 2


@pytest.mark.parametrize('bid_flag', [0, 0x4000])
def test_prepare_keeps_images_with_shape_name_and_description(tmp_path, bid_flag):
    source = tmp_path / 'shape-metadata.xls'
    png = legacy_book(source, shape_metadata=(
        (0x8380 | bid_flag, 'synthetic\0'.encode('utf-16le')),
        (0x8381 | bid_flag, '\0'.encode('utf-16le')),
    ))
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'complete'
    assert result['structured_contents'] == 1
    material = json.loads(Path(result['material_file']).read_text())
    images = material['prepared']['images']
    assert {image['spreadsheet_cell'] for image in images} == {'First!B3', 'Second!C4'}
    assert all(Path(image['path']).read_bytes() == png for image in images)


@pytest.mark.parametrize(('identifier', 'value'), [
    (0x8380, b''),
    (0x8381, b'\0'),
    (0x8380, 'unterminated'.encode('utf-16le')),
    (0x8381, 'description\0trailing\0'.encode('utf-16le')),
    (0x8382, b'\0\0'),
])
def test_prepare_rejects_invalid_or_unknown_complex_shape_metadata(tmp_path, identifier, value):
    source = tmp_path / 'invalid-shape-metadata.xls'
    legacy_book(source, shape_metadata=((identifier, value),))
    result = prepare(files=[source], output_dir=tmp_path / 'prepared')
    assert result['status'] == 'failed'
    assert result['error_code'] == 'attachment_content_incomplete'
