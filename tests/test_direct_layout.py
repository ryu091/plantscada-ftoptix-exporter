import copy
import unittest
import xml.etree.ElementTree as ET
from OptixLayout import Q, direct_parameters


def fixture():
    root = ET.Element(Q + 'UANodeSet')
    aliases = ET.SubElement(root, Q + 'Aliases')
    for name, number in [('Organizes', 35), ('HasComponent', 47), ('HasTypeDefinition', 40)]:
        ET.SubElement(aliases, Q + 'Alias', Alias=name).text = f'i={number}'
    for key, name, variable in [('group', 'G01', False), ('tag', 'Demo.G01_Tag', False),
                                ('prop', 'Demo.G01_Tag.Item Access Rights', True)]:
        node = ET.SubElement(root, Q + ('UAVariable' if variable else 'UAObject'),
                             NodeId=f'ns=1;s={key}', BrowseName='1:' + name)
        ET.SubElement(node, Q + 'DisplayName').text = name
        if variable:
            node.set('DataType', 'i=6')
        refs = ET.SubElement(node, Q + 'References')
        if not variable:
            ET.SubElement(refs, Q + 'Reference', ReferenceType='HasTypeDefinition').text = 'i=61'
            ET.SubElement(refs, Q + 'Reference', ReferenceType='Organizes' if key == 'group' else 'HasComponent').text = 'ns=1;s=' + ('tag' if key == 'group' else 'prop')
    return root


class DirectTests(unittest.TestCase):
    def test_reparents_and_renames_without_changing_identity_or_datatype(self):
        root = fixture()
        report = direct_parameters(root, 'Demo')
        self.assertEqual(report['removed_tag_folders'], ['ns=1;s=tag'])
        self.assertEqual(report['variables'], 1)
        self.assertEqual(root[-1].get('NodeId'), 'ns=1;s=prop')
        self.assertEqual(root[-1].get('BrowseName'), '1:G01_Tag.Item Access Rights')
        self.assertEqual(root[-1].get('DataType'), 'i=6')
        self.assertEqual(root[-2].find(Q+'References')[-1].text, 'ns=1;s=prop')
        self.assertEqual(root[-2].find(Q+'References')[-1].get('ReferenceType'), 'HasComponent')

    def test_preserves_top_level_tag_folder(self):
        root = fixture()
        root.remove(root[1])
        report = direct_parameters(root, 'Demo')
        self.assertEqual(report['removed_tag_folders'], [])
        self.assertEqual(report['folders'], 1)

    def test_preserves_hash_group_folder_even_with_only_variables(self):
        root = fixture()
        root[-2].set('BrowseName', '1:#Demo.Group')
        report = direct_parameters(root, 'Demo')
        self.assertEqual(report['removed_tag_folders'], [])
        self.assertEqual(root[-2].get('BrowseName'), '1:Group')

    def test_updates_inverse_and_parent_attribute(self):
        root = fixture()
        root[-1].set('ParentNodeId', 'ns=1;s=tag')
        ET.SubElement(root[-1].find(Q+'References'), Q+'Reference', ReferenceType='HasComponent', IsForward='false').text = 'ns=1;s=tag'
        direct_parameters(root, 'Demo')
        self.assertEqual(root[-1].get('ParentNodeId'), 'ns=1;s=group')
        self.assertEqual(root[-1].find(Q+'References')[0].text, 'ns=1;s=group')

    def test_rejects_dangling_nonhierarchical_reference(self):
        root = fixture()
        ET.SubElement(root[-1].find(Q+'References'), Q+'Reference', ReferenceType='i=32').text = 'ns=1;s=tag'
        with self.assertRaisesRegex(ValueError, 'Non-containment'):
            direct_parameters(root, 'Demo')

    def test_rejects_tag_with_nonhierarchical_reference(self):
        root = fixture()
        ET.SubElement(root[-2].find(Q+'References'), Q+'Reference', ReferenceType='i=32').text = 'ns=1;s=prop'
        with self.assertRaisesRegex(ValueError, 'non-containment'):
            direct_parameters(root, 'Demo')

    def test_rejects_collision_created_by_prefix_removal(self):
        root = fixture()
        prop = copy.deepcopy(root[-1])
        prop.set('NodeId', 'ns=1;s=other')
        prop.set('BrowseName', '1:G01_Tag.Item Access Rights')
        root.append(prop)
        ET.SubElement(root[1].find(Q+'References'), Q+'Reference', ReferenceType='HasComponent').text = 'ns=1;s=other'
        with self.assertRaisesRegex(ValueError, 'collision'):
            direct_parameters(root, 'Demo')


if __name__ == '__main__':
    unittest.main()
