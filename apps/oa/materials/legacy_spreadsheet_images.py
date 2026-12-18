from __future__ import annotations

from collections import Counter
from io import StringIO
from pathlib import Path
import struct

from xlrd.compdoc import CompDoc
from openpyxl.utils import get_column_letter


PICTURE = 0x08
DROPDOWN = 0x14
HEADER_FOOTER_PICTURE = 0x866
AUTO_FILTER_BEHAVIOR = 0x0301
CONTROL_STYLE_PROPERTIES = {0x007f, 0x00bf, 0x03bf}


def _records(data, *, office=False):
    data = memoryview(data)
    position = 0
    header = 8 if office else 4
    while position < len(data):
        if position + header > len(data):
            raise ValueError('legacy_spreadsheet_record_truncated')
        if office:
            options, kind, length = struct.unpack_from('<HHI', data, position)
        else:
            kind, length = struct.unpack_from('<HH', data, position)
            options = 0
        end = position + header + length
        if end > len(data):
            raise ValueError('legacy_spreadsheet_record_truncated')
        yield position, kind, options, data[position + header:end]
        position = end


def _substream(workbook, start, stream_type):
    records = []
    for record in _records(memoryview(workbook)[start:]):
        records.append(record)
        if record[1] == 0xa:
            if record[3]:
                raise ValueError('legacy_spreadsheet_stream_incomplete')
            break
    if (not records or records[-1][1] != 0xa or records[0][1] != 0x809
            or records[0][3][:4] != struct.pack('<HH', 0x600, stream_type)
            or any(record[1] == 0x809 for record in records[1:])):
        raise ValueError('legacy_spreadsheet_format_unsupported')
    return records, start + records[-1][0] + 4


def _walk(data, depth=0):
    if depth > 32:
        raise ValueError('spreadsheet_image_limit')
    for _, kind, options, content in _records(data, office=True):
        yield kind, options, content
        if options & 15 == 15:
            yield from _walk(content, depth + 1)


def _header_footer_metadata_only(content):
    if (not 14 <= len(content) <= 8224 or content[:12] != struct.pack('<H10x', HEADER_FOOTER_PICTURE)
            or content[12] & 7 != 2 or content[13]):
        return False
    containers = list(_records(content[14:], office=True))
    if [(kind, options) for _, kind, options, _ in containers] != [(0xf000, 0xf)]:
        return False
    children = list(_records(containers[0][3], office=True))
    if [(kind, options) for _, kind, options, _ in children] != [(0xf006, 0), (0xf11e, 0x40)]:
        return False
    drawing_ids, split_colors = (entry[3] for entry in children)
    if len(drawing_ids) < 16 or len(split_colors) != 16:
        return False
    clusters = struct.unpack_from('<I', drawing_ids, 4)[0]
    return clusters >= 1 and len(drawing_ids) == 16 + (clusters - 1) * 8


def _blips(group):
    records = list(_walk(group))
    if any(kind not in {0xf000, 0xf001, 0xf006, 0xf007, 0xf00b, 0xf11e} for kind, _, _ in records):
        raise ValueError('legacy_spreadsheet_drawing_unsupported')
    stores = [(options, content) for kind, options, content in records if kind == 0xf001]
    if len(stores) > 1:
        raise ValueError('legacy_spreadsheet_store_ambiguous')
    if not stores:
        return []
    options, content = stores[0]
    entries = list(_records(content, office=True))
    if len(entries) != options >> 4 or len(entries) > 1000:
        raise ValueError('legacy_spreadsheet_store_incomplete')
    images = []
    for _, kind, _, entry in entries:
        if kind != 0xf007 or len(entry) < 36:
            raise ValueError('legacy_spreadsheet_blip_unsupported')
        size, references = struct.unpack_from('<II', entry, 20)
        start = 36 + entry[33]
        if not references and len(entry) == start:
            images.append(None)
            continue
        embedded = list(_records(entry[start:], office=True))
        if len(embedded) != 1 or size != len(entry) - start:
            raise ValueError('legacy_spreadsheet_blip_incomplete')
        _, kind, options, content = embedded[0]
        formats = {
            0xf01d: ('.jpg', {0x46a: 17, 0x46b: 33, 0x6e2: 17, 0x6e3: 33}),
            0xf01e: ('.png', {0x6e0: 17, 0x6e1: 33}),
            0xf029: ('.tiff', {0x6e4: 17, 0x6e5: 33}),
            0xf02a: ('.jpg', {0x46a: 17, 0x46b: 33, 0x6e2: 17, 0x6e3: 33}),
        }
        if kind not in formats or options & 15:
            raise ValueError('legacy_spreadsheet_blip_unsupported')
        suffix, offsets = formats[kind]
        offset = offsets.get(options >> 4)
        if offset is None or len(content) <= offset:
            raise ValueError('legacy_spreadsheet_blip_incomplete')
        images.append((content[offset:], suffix, references))
    return images


def _object_type(content):
    parts = list(_records(content))
    if not parts or parts[0][1] != 0x15 or len(parts[0][3]) != 18:
        raise ValueError('legacy_spreadsheet_object_unsupported')
    kind, _, flags = struct.unpack_from('<HHH', parts[0][3])
    kinds = [part[1] for part in parts]
    if kind == DROPDOWN and flags & 0x100 and kinds == [0x15, 0x0c, 0x13]:
        data = parts[2][3]
        if len(parts[1][3]) != 20 or len(data) != 20:
            raise ValueError('legacy_spreadsheet_object_incomplete')
        formula_size, lines, _, behavior, edit_id = struct.unpack_from('<5H', data)
        if formula_size or lines or behavior != AUTO_FILTER_BEHAVIOR or edit_id or any(data[16:]):
            raise ValueError('legacy_spreadsheet_object_unsupported')
        return kind
    if kind != PICTURE or kinds != [0x15, 7, 8, 0]:
        raise ValueError('legacy_spreadsheet_object_unsupported')
    if len(parts[1][3]) != 2 or len(parts[2][3]) != 2 or parts[3][3]:
        raise ValueError('legacy_spreadsheet_object_incomplete')
    if struct.unpack('<H', parts[2][3])[0] & ~0x101:
        raise ValueError('legacy_spreadsheet_object_unsupported')
    return kind


def _sheet_images(drawing, blips, name, object_types, filter_columns):
    images = []
    objects = iter(object_types)
    filter_cells = []
    for kind, _, content in _walk(drawing):
        if kind not in {0xf002, 0xf003, 0xf004, 0xf008, 0xf009, 0xf00a, 0xf00b, 0xf010, 0xf011}:
            raise ValueError('legacy_spreadsheet_shape_unsupported')
        if kind != 0xf004:
            continue
        properties, anchors, shapes, clients = [], [], [], []
        filter_style_only = True
        for _, kind, options, value in _records(content, office=True):
            if kind == 0xf00a:
                shapes.append((options >> 4, value))
            elif kind == 0xf00b:
                count = options >> 4
                if options & 15 != 3 or len(value) < count * 6:
                    raise ValueError('legacy_spreadsheet_property_incomplete')
                complex_end = count * 6
                for index in range(count):
                    property_id, number = struct.unpack_from('<HI', value, index * 6)
                    if property_id not in CONTROL_STYLE_PROPERTIES:
                        filter_style_only = False
                    property_type = property_id & 0x3fff
                    if property_type in {0x105, 0x380, 0x381}:
                        if property_id & 0x8000:
                            if number % 2 or complex_end + number > len(value):
                                raise ValueError('legacy_spreadsheet_property_incomplete')
                            property_text = bytes(value[complex_end:complex_end + number]).decode('utf-16le')
                            if ((property_text and not property_text.endswith('\0'))
                                    or (property_type != 0x105 and property_text.count('\0') != 1)):
                                raise ValueError('legacy_spreadsheet_property_incomplete')
                            complex_end += number
                        elif number:
                            raise ValueError('legacy_spreadsheet_property_incomplete')
                        continue
                    if property_id & 0x8000 or property_id & 0x4000 and property_id != 0x4104:
                        raise ValueError('legacy_spreadsheet_property_unsupported')
                    if property_type == 0x104:
                        if property_id != 0x4104:
                            raise ValueError('legacy_spreadsheet_blip_unsupported')
                        properties.append(number)
                if complex_end != len(value):
                    raise ValueError('legacy_spreadsheet_property_incomplete')
            elif kind == 0xf010:
                anchors.append(value)
            elif kind == 0xf011:
                clients.append(value)
        if len(shapes) != 1 or len(shapes[0][1]) != 8:
            raise ValueError('legacy_spreadsheet_shape_incomplete')
        shape_type, shape = shapes[0]
        flags = struct.unpack_from('<I', shape, 4)[0]
        if flags & 5 == 5 and not properties and not clients:
            continue
        object_type = next(objects, None)
        if flags & 0x12 or len(anchors) != 1 or len(clients) != 1:
            raise ValueError('legacy_spreadsheet_shape_unsupported')
        if len(anchors[0]) != 18:
            raise ValueError('legacy_spreadsheet_image_unresolved')
        _, col, _, row, _, end_col, _, end_row, _ = struct.unpack('<9H', anchors[0])
        if col > 255 or end_col > 255 or end_col < col or end_row < row:
            raise ValueError('legacy_spreadsheet_anchor_invalid')
        if object_type == DROPDOWN:
            if (shape_type != 201 or flags != 0xa00 or not filter_style_only or clients[0]
                    or end_col != col + 1 or end_row != row + 1):
                raise ValueError('legacy_spreadsheet_shape_unsupported')
            filter_cells.append((row, col))
            continue
        if object_type != PICTURE or shape_type != 75 or len(properties) != 1:
            raise ValueError('legacy_spreadsheet_shape_unsupported')
        index = properties[0]
        if not 1 <= index <= len(blips) or blips[index - 1] is None:
            raise ValueError('legacy_spreadsheet_image_unresolved')
        image, suffix, _ = blips[index - 1]
        images.append((image, suffix, f'{name}!{get_column_letter(col + 1)}{row + 1}', index))
    if next(objects, None) is not None or len(filter_cells) != filter_columns:
        raise ValueError('legacy_spreadsheet_drawing_incomplete')
    if filter_cells:
        row, first = min(filter_cells)
        if sorted(filter_cells) != [(row, first + i) for i in range(filter_columns)]:
            raise ValueError('legacy_spreadsheet_anchor_invalid')
    return images


def images(path: Path):
    if path.stat().st_size > 300_000_000:
        raise ValueError('spreadsheet_image_limit')
    document = CompDoc(path.read_bytes(), logfile=StringIO())
    workbook = document.get_named_stream('Workbook')
    if workbook is None:
        raise ValueError('legacy_spreadsheet_format_unsupported')
    global_records, global_end = _substream(workbook, 0, 5)
    sheets, group = [], bytearray()
    continuation = False
    header_footer_group_seen = False
    previous_kind = None
    for _, kind, _, content in global_records:
        if kind in {0x2f, 0x7f, 0xe9, 0xec} or kind == 0x3c and previous_kind == HEADER_FOOTER_PICTURE:
            raise ValueError('legacy_spreadsheet_image_unsupported')
        if kind == HEADER_FOOTER_PICTURE:
            if header_footer_group_seen or not _header_footer_metadata_only(content):
                raise ValueError('legacy_spreadsheet_image_unsupported')
            header_footer_group_seen = True
        if kind == 0x85:
            if len(content) < 8 or content[5] != 0 or content[7] not in {0, 1}:
                raise ValueError('legacy_spreadsheet_sheet_unsupported')
            length = content[6] * (2 if content[7] else 1)
            if len(content) != 8 + length:
                raise ValueError('legacy_spreadsheet_sheet_incomplete')
            name = bytes(content[8:]).decode('utf-16le' if content[7] else 'latin1')
            sheets.append((struct.unpack_from('<I', content)[0], name))
        if kind == 0xeb or kind == 0x3c and continuation:
            group.extend(content)
            continuation = True
        else:
            continuation = False
        previous_kind = kind
    starts = [start for start, _ in sheets]
    if not sheets or len(sheets) > 1000 or len(set(starts)) != len(starts) or min(starts) != global_end:
        raise ValueError('legacy_spreadsheet_sheet_ownership_incomplete')
    sheet_records = {}
    ordered = sorted(starts)
    for index, start in enumerate(ordered):
        records, end = _substream(workbook, start, 0x10)
        if index + 1 < len(ordered):
            if end != ordered[index + 1]:
                raise ValueError('legacy_spreadsheet_sheet_ownership_incomplete')
        elif any(workbook[end:]):
            raise ValueError('legacy_spreadsheet_stream_incomplete')
        sheet_records[start] = records
    blips = _blips(group)
    output = []
    for start, name in sheets:
        drawing = bytearray()
        object_types = []
        filter_columns = 0
        continuation = False
        for _, kind, _, content in sheet_records[start]:
            if kind == 0xa:
                break
            if kind == 0xec or kind == 0x3c and continuation:
                drawing.extend(content)
                continuation = True
            else:
                continuation = False
            if kind in {0x7f, 0xe9, HEADER_FOOTER_PICTURE}:
                raise ValueError('legacy_spreadsheet_image_unsupported')
            if kind == 0x9d:
                if filter_columns or len(content) != 2:
                    raise ValueError('legacy_spreadsheet_object_incomplete')
                filter_columns = struct.unpack('<H', content)[0]
                if not 1 <= filter_columns <= 256:
                    raise ValueError('legacy_spreadsheet_object_incomplete')
            if kind == 0x5d:
                object_types.append(_object_type(content))
        output.extend(_sheet_images(drawing, blips, name, object_types, filter_columns))
        if len(output) > 1000:
            raise ValueError('spreadsheet_image_limit')
    references = Counter(index for _, _, _, index in output)
    if any(image is not None and references[index] != image[2] for index, image in enumerate(blips, 1)):
        raise ValueError('legacy_spreadsheet_image_ownership_incomplete')
    return [(content, suffix, cell) for content, suffix, cell, _ in output]
