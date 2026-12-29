"""Offline Optix NodeSet generation with sibling-based Field reconstruction."""
import csv
from collections import Counter, defaultdict
from urllib.parse import quote
from xml.etree import ElementTree as ET

from OptixLayout import UA_URI, name_under_folder
from PlantScadaMapping import BASE_TYPES, BUILTINS, profile_type, scale_class
from ResumeState import NS

TYPE_IDS = {v: k for k, v in BUILTINS.items()}
COLUMNS = ('Project', 'Record', 'Cluster', 'Tag', 'Device', 'Address', 'ConfiguredType',
           'RawZero', 'RawFull', 'EngZero', 'EngFull', 'Units', 'Scale', 'AssignedFieldType',
           'ReferenceFieldType', 'Output', 'FieldNodeId', 'IdentifierStem', 'Sources', 'ReviewReason',
           'InferredField', 'ParentNodeId')


def field_type(tag, observed, reasons):
    kind = tag['TYPE'].strip().upper()
    scale = scale_class(tag)
    assigned = profile_type(kind, scale)
    if not assigned:
        reasons.add('Uncertain scale or type: ' + scale)
        if scale == 'blank_eng_zero_different_full' and kind in ('REAL', 'INT', 'LONG', 'UINT', 'ULONG'):
            assigned = 'Double'
        elif scale == 'blank_eng_zero_same_full':
            assigned = BASE_TYPES.get(kind)
        assigned = assigned or (observed if observed in TYPE_IDS else None) or BASE_TYPES.get(kind)
    if not assigned:
        reasons.add('Unknown type: inspect BaseDataType')
        assigned = 'BaseDataType'
    if observed and assigned != observed:
        reasons.add('Configured conversion differs from reference')
    return assigned


def safe_cell(value):
    text = str(value)
    if text.lstrip().startswith(('=', '+', '-', '@')) and not text.replace('-', '', 1).replace('.', '', 1).isdigit():
        return "'" + text
    return text


def write_nodeset(path, uri, folders, variables, progress=None):
    """Write the Optix direct layout with forward containment and standard type definitions."""
    root = ET.Element('UANodeSet', xmlns=NS, **{
        'xmlns:xsd': 'http://www.w3.org/2001/XMLSchema',
        'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
        'xmlns:uax': 'http://opcfoundation.org/UA/2008/02/Types.xsd'})
    ET.SubElement(ET.SubElement(root, 'NamespaceUris'), 'Uri').text = uri
    model = ET.SubElement(ET.SubElement(root, 'Models'), 'Model', ModelUri=uri)
    ET.SubElement(model, 'RequiredModel', ModelUri=UA_URI)
    aliases = ET.SubElement(root, 'Aliases')
    for kind in sorted({data[2] for data in variables.values()}):
        ET.SubElement(aliases, 'Alias', Alias=kind).text = TYPE_IDS[kind]
    for kind, number in [('HasComponent', 47), ('HasTypeDefinition', 40)]:
        ET.SubElement(aliases, 'Alias', Alias=kind).text = f'i={number}'

    children = defaultdict(list)
    for ident, (parent, *_) in variables.items():
        children[parent].append(ident)
    if folders.keys() & variables.keys():
        raise ValueError('A folder and variable share a NodeId')
    used = defaultdict(set)

    def node(kind, ident, parent, name, definition, **attrs):
        original = name
        index = 1
        while name.casefold() in used[parent]:
            index += 1
            name = f'{original} ({index})'
        used[parent].add(name.casefold())
        elem = ET.SubElement(root, kind, NodeId=ident, BrowseName='1:' + name, **attrs)
        ET.SubElement(elem, 'DisplayName', Locale='en').text = name
        ET.SubElement(elem, 'Description', Locale='en')
        refs = ET.SubElement(elem, 'References')
        for child in children.get(ident, ()):
            ET.SubElement(refs, 'Reference', ReferenceType='HasComponent').text = child
        ET.SubElement(refs, 'Reference', ReferenceType='HasTypeDefinition').text = definition

    for ident, name in folders.items():
        if ident in children:
            node('UAObject', ident, None, name, 'i=61')
    for index, (ident, (parent, name, dtype, attrs)) in enumerate(variables.items()):
        if progress and index % 2048 == 0:
            progress(f'Building {path.name} · {index:,} / {len(variables):,}')
        node('UAVariable', ident, parent, name, 'i=63', DataType=dtype, **attrs)
    ET.indent(root)
    if progress:
        progress('Writing ' + path.name)
    temp = path.with_suffix('.partial')
    ET.ElementTree(root).write(temp, encoding='utf-8', xml_declaration=True)
    root.clear()
    for _, elem in ET.iterparse(temp):
        elem.clear()
    temp.rename(path)


def export(output, project, tags, check, capture, progress=None):
    uri = check['namespace_uri'] if check else 'urn:offline:plant-scada:' + quote(project, safe='')
    observations = check['observations'] if check else {}
    normal, drafts, folders, reviews = {}, {}, {}, []
    inferred_count = 0
    counts = Counter(r['CLUSTER'] + '.' + r['NAME'] for r in tags)
    excluded = 0
    for index, row in enumerate(tags):
        if progress and index % 128 == 0:
            progress(f'Mapping tags · {index:,} / {len(tags):,}')
        cluster, name = row['CLUSTER'], row['NAME']
        key = cluster + '.' + name

        def review(reasons, filename='', ident='', assigned='', observed='', sources=(), base='',
                   inferred=False, parent=None):
            if reasons:
                reviews.append([row['project'], row['record'], cluster, name, row['UNIT'], row['ADDR'],
                                row['TYPE'], *(row.get(k, '') for k in
                                               ('RAW_ZERO', 'RAW_FULL', 'ENG_ZERO', 'ENG_FULL', 'ENG_UNITS')),
                                scale_class(row), assigned, observed or '', filename, ident,
                                base, ' | '.join(sorted(sources)), ' | '.join(sorted(reasons)),
                                'Yes' if inferred else 'No', parent or ''])

        if not name or not cluster or counts[key] != 1 or (check and key in check.get('duplicates', {})):
            review({'Excluded: missing cluster/name or duplicate logical identity'})
            excluded += 1
            continue
        # Normalise only the namespace index. Retain every distinct captured identifier.
        groups = defaultdict(list)
        for source, entry in observations.get(key, {}).items():
            for original, props in entry['identifiers'].items():
                groups['ns=1;' + original.split(';', 1)[1]].append((source, original, props))

        if not groups:
            # A separate engineering namespace cannot be mistaken for the server's browse URI.
            reasons = {'Engineering placeholder only: no captured address or array rank'}
            assigned = field_type(row, None, reasons)
            ident = 'ns=1;s=offline/' + quote(cluster, safe='') + '/' + quote(name, safe='') + '.Field'
            drafts[ident] = (None, key + '.Field', assigned, {})
            review(reasons, 'EngineeringDraft.xml', ident, assigned)
            continue

        field_count = sum(any('Field' in props for _, _, props in items) for items in groups.values())
        for stem, items in sorted(groups.items()):
            reasons, sources, parents = set(), set(), {}
            if len(groups) > 1:
                reasons.add('Multiple captured identifiers: verify prefix before binding')
            combined = {}
            for source, original, props in items:
                sources.add(source)
                attributes, links, labels = capture[source]
                for suffix, dtype in props.items():
                    raw_id = original + '.' + suffix
                    pair = (dtype, attributes[raw_id])
                    if suffix in combined and combined[suffix] != pair:
                        reasons.add('Reference disagreement: ' + suffix)
                    combined.setdefault(suffix, pair)
                    for parent in links.get(raw_id, ()):
                        if parent in labels and parent.partition(';')[0] == original.partition(';')[0]:
                            parents['ns=1;' + parent.partition(';')[2]] = labels[parent]
            parent = None
            if len(parents) == 1:
                parent, folder = next(iter(parents.items()))
                folders.setdefault(parent, folder or key)
            elif len(parents) > 1:
                reasons.add('Conflicting folder references: placed at root')
            else:
                reasons.add('No captured folder: placed at root')
            observed = combined.get('Field', (None,))[0]
            assigned = field_type(row, observed, reasons)
            field_id = stem + '.Field'
            inferred = False
            if 'Field' not in combined:
                if field_count:
                    reasons.add('Field observed only under another identifier')
                    field_id = assigned = ''
                elif len(groups) == 1 and parent is not None:
                    # Follow the same containment and display-name rules as captured siblings.
                    combined['Field'] = (assigned, {})
                    inferred = True
                    inferred_count += 1
                    reasons.add('Inferred .Field address: existence, access and array rank unverified')
                else:
                    reasons.add('No unique identifier and parent pair: no Field generated')
                    field_id = assigned = ''
            elif not observed:
                reasons.add('No declared Field type')
            if 'Valid' not in combined:
                reasons.add('Valid absent from reference')
            for suffix, (dtype, attrs) in combined.items():
                ident = stem + '.' + suffix
                if suffix == 'Field':
                    dtype = assigned
                    if attrs.get('ValueRank', '-1') != '-1' and not attrs.get('ArrayDimensions'):
                        reasons.add('Check array dimensions')
                if dtype not in TYPE_IDS:
                    reasons.add('Check unsupported property type: ' + suffix)
                    dtype = 'BaseDataType'
                if parent == stem:
                    display = suffix
                elif parent:
                    display = name_under_folder(name, folders[parent]) + '.' + suffix
                else:
                    display = key + '.' + suffix
                if len(groups) > 1 and (suffix != 'Field' or field_count > 1):
                    display += ' [' + stem.split(';s=', 1)[1].split(':', 1)[0] + ']'
                if ident in normal:
                    raise ValueError(f'Duplicate variable identifier {ident}')
                normal[ident] = (parent, display, dtype, attrs)
            review(reasons, 'Optix.xml', field_id, assigned, observed, sources, stem, inferred, parent)

    if normal:
        write_nodeset(output / 'Optix.xml', uri, folders, normal, progress)
    if drafts:
        write_nodeset(output / 'EngineeringDraft.xml', 'urn:offline:plant-scada:' + quote(project, safe=''),
                      {}, drafts)
    with (output / 'DataType_Review.csv').open('x', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        writer.writerows([safe_cell(cell) for cell in r] for r in reviews)
    return dict(captured_variables=len(normal) - inferred_count, review_fields=inferred_count, placeholders=len(drafts),
                review_rows=len(reviews), excluded=excluded)
