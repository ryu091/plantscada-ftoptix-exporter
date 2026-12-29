import tempfile
import unittest
from pathlib import Path

from PlantScadaMapping import analyse, scale_class
from PlantScadaOffline import NS, compare


class MappingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'sample.xml'
        self.tag = dict(CLUSTER='West', NAME='A.B', TYPE='INT', UNIT='D', record=4,
                        project='Demo', RAW_ZERO='0', RAW_FULL='100', ENG_ZERO='0', ENG_FULL='1')

    def run_map(self, tags, nodes):
        self.path.write_text(
            f'<UANodeSet xmlns="{NS[1:-1]}"><NamespaceUris><Uri>other</Uri><Uri>urn:test</Uri>'
            '</NamespaceUris><Aliases><Alias Alias="Scaled">i=11</Alias></Aliases>'
            + nodes + '</UANodeSet>')
        check = compare(tags, [self.path], 'urn:test')
        return analyse(tags, check)

    def test_multiple_clusters_and_aliases(self):
        result = self.run_map([self.tag, dict(self.tag, CLUSTER='East', ENG_FULL='100.0')],
            '<UAVariable NodeId="ns=2;s=51:West.A.B.Field" DataType="Scaled"/>'
            '<UAVariable NodeId="ns=2;s=East.A.B.Field" DataType="ns=0;i=4"/>')
        self.assertEqual(result['profile_checks'], {'agree': 2})
        self.assertEqual(result['tags']['West.A.B']['declared_type'], 'Double')
        self.assertEqual(result['tags']['East.A.B']['declared_type'], 'Int16')

    def test_missing_and_stale_references(self):
        result = self.run_map([self.tag, dict(self.tag, NAME='Second'), dict(self.tag, NAME='New')],
            '<UAVariable NodeId="ns=2;s=51:West.A.B.Field" DataType="Scaled"/>'
            '<UAVariable NodeId="ns=2;s=52:West.Second.Comment" DataType="String"/>')
        second = result['tags']['West.Second']
        self.assertEqual(second['candidate_only'], 'Double')
        self.assertIsNone(second['declared_type'])
        self.assertEqual(second['field_ids'], [])
        self.assertEqual(result['tags']['West.New']['field_status'], 'no_reference')
        self.assertNotIn('candidate_only', result['tags']['West.New'])

    def test_ambiguous_ids_and_unknown_type(self):
        result = self.run_map([self.tag],
            '<UAVariable NodeId="ns=2;s=1:West.A.B.Field" DataType="Scaled"/>'
            '<UAVariable NodeId="ns=2;s=2:West.A.B.Field" DataType="Float"/>')
        entry = result['tags']['West.A.B']
        self.assertEqual(entry['field_status'], 'conflicting')
        self.assertEqual(len(entry['field_ids']), 2)
        self.assertIsNone(entry['declared_type'])
        result = self.run_map([dict(self.tag, TYPE='UNKNOWN')],
            '<UAVariable NodeId="ns=2;s=1:West.A.B.Field" DataType="Float"/>')
        self.assertEqual(result['profile_checks'], {'insufficient_evidence': 1})

    def test_scale_evidence(self):
        self.assertEqual(scale_class(dict(self.tag, RAW_FULL='1.00')), 'identity')
        self.assertEqual(scale_class(dict(self.tag, ENG_ZERO='')), 'blank_eng_zero_different_full')
        self.assertEqual(scale_class(dict(self.tag, ENG_ZERO='0')), 'changed')
        self.assertEqual(scale_class(dict(self.tag, RAW_FULL='NaN')), 'invalid')
        self.assertEqual(scale_class(dict(self.tag, RAW_FULL='0')), 'invalid')
        self.assertEqual(scale_class(dict(self.tag, ENG_FULL='')), 'incomplete')
        result = self.run_map([self.tag],
            '<UAVariable NodeId="ns=2;s=1:West.A.B.Field" DataType="Int16"/>')
        self.assertEqual(result['profile_checks'], {'disagree': 1})
