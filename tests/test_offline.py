import struct
import tempfile
import unittest
from pathlib import Path

from PlantScadaOffline import NS, URI, catalogue, compare, read_dbf, TABLES


def table(folder, name, rows):
    fields = TABLES[name].split()
    header = bytearray(32)
    struct.pack_into('<B3xIHH', header, 0, 3, len(rows), 34 + 32 * len(fields), 1 + 16 * len(fields))
    for field in fields:
        header.extend(struct.pack('<11sc4xB15x', field.encode(), b'C', 16))
    header.extend(b'\r\0')
    for row in rows:
        header.extend(row.get('flag', ' ').encode())
        for field in fields:
            header.extend(row.get(field, '').encode('cp1252').ljust(16))
    path = folder / (name + '.DBF')
    path.write_bytes(header + b'\x1a')
    return path


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tag = dict(NAME='A.B', CLUSTER='C', TYPE='DIGITAL')

    def test_deleted_encoding_and_truncation(self):
        path = table(self.root, 'cluster', [dict(NAME='café'), dict(flag='*')])
        with self.assertRaisesRegex(ValueError, 'encoding'):
            read_dbf(path)
        rows, info = read_dbf(path, 'cp1252')
        self.assertEqual(rows, [dict(NAME='café', record=1)])
        self.assertEqual(info['deleted'], [2])
        path.write_bytes(path.read_bytes()[:-3])
        with self.assertRaises(ValueError):
            read_dbf(path)

    def test_nested_include_and_equipment(self):
        main, sub, lib = [self.root / n for n in ('Main', 'Sub', 'Lib')]
        for folder in (main, sub, lib):
            folder.mkdir()
            table(folder, 'variable', [])
        table(main, 'include', [dict(NAME='Sub')] * 2)
        table(sub, 'include', [dict(NAME='Lib')])
        table(lib, 'include', [])
        table(main, 'variable', [dict(self.tag, EQUIP='E', TAGGENLINK='T.1', UNIT='PLC')])
        table(main, 'units', [dict(NAME='PLC', SERVER='IO')])
        table(main, 'scanner', [dict(NAME='IO', CLUSTER='C')])
        table(main, 'equip', [dict(NAME='E', CLUSTER='C', TYPE='T')])
        table(lib, 'eqtype', [dict(NAME='T', TEMPLATE='type.xml')])
        (lib / 'type.xml').touch()
        result = catalogue(main)
        self.assertEqual(len(result['projects']), 3)
        links = result['tags'][0]['links']
        self.assertEqual(links['eqtype'], ['Lib', 1])
        self.assertEqual(links['scanner'], ['Main', 1])
        self.assertEqual(links['generation_source'], 'T.1')
        table(lib, 'include', [dict(NAME='Main')])
        with self.assertRaisesRegex(ValueError, 'cycle'):
            catalogue(main)
        table(lib, 'include', [dict(NAME='Missing')])
        with self.assertRaisesRegex(ValueError, 'Unresolved'):
            catalogue(main)

    def test_overlap_dotted_names_and_type_disagreement(self):
        files = []
        for prefix, datatype in [('7', 'Boolean'), ('8', 'Float')]:
            path = self.root / (prefix + '.xml')
            path.write_text(f'<UANodeSet xmlns="{NS[1:-1]}"><NamespaceUris><Uri>other</Uri>'
                            f'<Uri>{URI}</Uri></NamespaceUris><UAVariable '
                            f'NodeId="ns=2;s={prefix}:C.A.B.Field" DataType="{datatype}"/></UANodeSet>')
            files.append(path)
        report = compare([self.tag], files)
        self.assertTrue(report['names_match'])
        self.assertEqual(report['multiple_prefixes'], {'C.A.B': ['7', '8']})
        self.assertIn('C.A.B.Field', report['conflicting_types'])
        self.assertEqual(report['absent_properties']['Valid'], ['C.A.B'])
        self.assertFalse(compare([self.tag] * 2, files)['names_match'])
        self.assertFalse(compare([dict(self.tag, CLUSTER='D')], files)['names_match'])
