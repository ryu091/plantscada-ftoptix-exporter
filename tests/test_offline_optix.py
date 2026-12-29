import csv
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

from OfflineOptix import export
from PlantScadaOffline import compare, NS


class OptixExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.tag = dict(project='Demo', record=1, CLUSTER='West', NAME='A&B', TYPE='INT',
                        UNIT='A', ADDR='=1+2', RAW_ZERO='0', RAW_FULL='500', ENG_ZERO='0', ENG_FULL='5')

    def generate(self, nodes):
        path = self.path / 'source.xml'
        path.write_text(f'<UANodeSet xmlns="{NS[1:-1]}"><NamespaceUris><Uri>other</Uri>'
                        '<Uri>urn:demo</Uri></NamespaceUris>' + nodes + '</UANodeSet>')
        capture = {}
        check = compare([self.tag], [path], 'urn:demo', capture)
        return export(self.path, 'Demo', [self.tag], check, capture)

    def reviews(self):
        with (self.path / 'DataType_Review.csv').open(encoding='utf-8-sig', newline='') as f:
            return list(csv.DictReader(f))

    def test_scaled_rank_and_remapping(self):
        self.generate('<UAObject NodeId="ns=2;s=7:#West.P" BrowseName="2:P"><References>'
                      '<Reference ReferenceType="HasComponent">ns=2;s=9:West.A&amp;B.Field</Reference>'
                      '</References></UAObject><UAVariable NodeId="ns=2;s=9:West.A&amp;B.Field" '
                      'DataType="Int16" ValueRank="1" ArrayDimensions="5" AccessLevel="3"/>')
        root = ET.parse(self.path / 'Optix.xml')
        v = root.find(NS + 'UAVariable')
        self.assertEqual(v.get('DataType'), 'Double')
        self.assertEqual(v.get('NodeId'), 'ns=1;s=9:West.A&B.Field')
        self.assertEqual(v.get('ArrayDimensions'), '5')
        self.assertEqual(v.get('ValueRank'), '1')
        self.assertEqual(root.find('.//' + NS + 'Model').get('ModelUri'), 'urn:demo')
        self.assertEqual(root.find('.//' + NS + 'Reference').text, v.get('NodeId'))
        self.assertIn('differs', self.reviews()[0]['ReviewReason'])
        self.assertEqual(self.reviews()[0]['Address'], "'=1+2")

    def test_missing_field_inherits_sibling_parent(self):
        self.tag['ENG_ZERO'] = ''
        result = self.generate('<UAObject NodeId="ns=2;s=7:#West.P" BrowseName="2:P"><References>'
                               '<Reference ReferenceType="HasComponent">ns=2;s=9:West.A&amp;B.Comment</Reference>'
                               '</References></UAObject>'
                               '<UAVariable NodeId="ns=2;s=9:West.A&amp;B.Comment" DataType="String"/>')
        self.assertEqual(result['captured_variables'], 1)
        self.assertEqual(result['review_fields'], 1)
        self.assertFalse((self.path / 'CandidateFields.xml').exists())
        root = ET.parse(self.path / 'Optix.xml')
        sibling, candidate = root.findall(NS+'UAVariable')
        self.assertEqual(sibling.get('DataType'), 'String')
        self.assertEqual(candidate.get('BrowseName'), '1:A&B.Field')
        parent = root.find(NS+'UAObject')
        self.assertEqual([r.text for r in parent.iter(NS+'Reference') if r.get('ReferenceType') == 'HasComponent'],
                         [sibling.get('NodeId'), candidate.get('NodeId')])
        review = self.reviews()[0]
        self.assertEqual(review['Output'], 'Optix.xml')
        self.assertEqual(review['InferredField'], 'Yes')
        self.assertEqual(review['ParentNodeId'], parent.get('NodeId'))
        self.assertEqual(review['FieldNodeId'], candidate.get('NodeId'))
        self.assertEqual(candidate.get('DataType'), 'Double')
        self.assertNotIn('AccessLevel', candidate.attrib)
        self.assertIn('blank_eng_zero', self.reviews()[0]['ReviewReason'])

    def test_no_parent_does_not_invent_field(self):
        result = self.generate('<UAVariable NodeId="ns=2;s=9:West.A&amp;B.Comment" DataType="String"/>')
        self.assertEqual(result['review_fields'], 0)
        self.assertIn('no Field generated', self.reviews()[0]['ReviewReason'])

    def test_other_captured_prefix_prevents_inference(self):
        result = self.generate('<UAObject NodeId="ns=2;s=P" BrowseName="2:P"/>'
                               '<UAVariable NodeId="ns=2;s=9:West.A&amp;B.Comment" ParentNodeId="ns=2;s=P" DataType="String"/>'
                               '<UAVariable NodeId="ns=2;s=7:West.A&amp;B.Field" ParentNodeId="ns=2;s=P" DataType="Double"/>')
        self.assertEqual(result['review_fields'], 0)
        self.assertEqual(result['captured_variables'], 2)

    def test_two_field_ids_retained(self):
        self.generate(''.join(f'<UAVariable NodeId="ns=2;s={i}:West.A&amp;B.Field" DataType="Double"/>'
                              for i in (9, 21)))
        nodes = ET.parse(self.path / 'Optix.xml').findall(NS+'UAVariable')
        self.assertEqual(len({v.get('BrowseName') for v in nodes}), 2)
        self.assertEqual(len({v.get('NodeId') for v in nodes}), 2)
        self.assertEqual(len(self.reviews()), 2)

    def test_draft_no_reference(self):
        export(self.path, 'Demo', [self.tag, dict(self.tag, CLUSTER='E', TYPE='Undefined')], None, {})
        self.assertFalse((self.path / 'Optix.xml').exists())
        root = ET.parse(self.path / 'EngineeringDraft.xml')
        self.assertTrue(root.find('.//' + NS + 'Uri').text.startswith('urn:offline:'))
        self.assertEqual([v.get('DataType') for v in root.findall(NS+'UAVariable')], ['Double', 'BaseDataType'])
        self.assertEqual(len(self.reviews()), 2)
