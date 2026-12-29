"""Purely local NodeSet presentation transforms; no OPC UA client or session."""
import argparse
import base64
import io
import logging
from pathlib import Path
import re
import uuid
import xml.etree.ElementTree as ET

from ResumeState import Q, atomic_write, digest, encode

LAYOUT_VERSION = 2
LAYOUTS = ('original', 'optix-folders', 'optix-direct')
PLANT_URI = 'PlantSCADA.OPCUA.Browse'
UA_URI = 'http://opcfoundation.org/UA/'
UAX = '{http://opcfoundation.org/UA/2008/02/Types.xsd}'
HIERARCHICAL = {f'i={i}' for i in (33, 34, 35, 36, 44, 46, 47, 48, 49)}
ID_ATTRIBUTES = {'NodeId', 'ParentNodeId', 'DataType', 'ReferenceType',
                 'MethodDeclarationId', 'TypeDefinition', 'BaseType'}


def parse_id(value):
    """Canonical identity plus original identifier spelling (including semicolons)."""
    match = re.fullmatch(r'(?:ns=(\d+);)?([isgb])=(.*)', value, re.DOTALL)
    if not match:
        raise ValueError(f'Unsupported or invalid NodeId: {value!r}')
    ns, kind, identifier = int(match[1] or 0), match[2], match[3]
    if ns > 65535:
        raise ValueError(f'Invalid namespace index: {ns}')
    canonical = identifier
    if kind == 'i':
        if not identifier.isascii() or not identifier.isdigit() or int(identifier) > 4294967295:
            raise ValueError(f'Invalid numeric NodeId: {value}')
        canonical = str(int(identifier))
    elif kind == 'g':
        canonical = str(uuid.UUID(identifier))
    elif kind == 'b':
        canonical = base64.b64encode(base64.b64decode(identifier, validate=True)).decode()
    key = (f'ns={ns};' if ns else '') + kind + '=' + canonical
    return key, ns, kind + '=' + identifier


def pretty_xml(root, bindings=()):
    """Indent containers only, preserving whitespace-only scalar values."""
    def indent(element, level=0):
        if not len(element):
            return
        if element.text is None or not element.text.strip():
            element.text = '\n' + '  ' * (level + 1)
        for index, child in enumerate(element):
            indent(child, level + 1)
            if child.tail is None or not child.tail.strip():
                child.tail = '\n' + '  ' * (level if index == len(element) - 1 else level + 1)
    indent(root)
    standard = [('xsd', 'http://www.w3.org/2001/XMLSchema'),
                ('xsi', 'http://www.w3.org/2001/XMLSchema-instance'),
                ('uax', UAX[1:-1])]
    # Preserve declared QName prefixes even when only used in text/attributes.
    for prefix, uri in list(bindings) + standard:
        if prefix and f'xmlns:{prefix}='.encode() not in ET.tostring(root):
            root.set('xmlns:' + prefix, uri)
    data = ET.tostring(root, encoding='utf-8', xml_declaration=True) + b'\n'
    ET.fromstring(data)
    return data


def transform(data, layout='original'):
    if layout not in LAYOUTS:
        raise ValueError(f'Unknown layout: {layout}')
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
        raise ValueError('DTD/entity declarations are not supported')
    bindings = []
    for event, item in ET.iterparse(io.BytesIO(data), events=('start-ns', 'start')):
        if event == 'start':
            break
        bindings.append(item)
    root = ET.fromstring(data)
    if root.tag != Q + 'UANodeSet':
        raise ValueError('Expected a UANodeSet XML document')
    report = dict(layout=layout, layout_version=LAYOUT_VERSION, source_sha256=digest(data))
    if layout in ('optix-folders', 'optix-direct'):
        report.update(folder_layout(root))
        if layout == 'optix-direct':
            report.update(direct_parameters(root, report['project_prefix']))
            remaining = {e.get('NodeId') for e in root if e.get('NodeId')}
            report['nodeid_mapping'] = {k: v for k, v in report['nodeid_mapping'].items() if v in remaining}
    result = pretty_xml(root, bindings)
    report['output_sha256'] = digest(result)
    return result, report


def folder_layout(root):
    for tag in ('NamespaceUris', 'Models', 'Aliases'):
        if len(root.findall(Q + tag)) != 1:
            raise ValueError(f'Expected one {tag} header')
    uris = [UA_URI] + [e.text for e in root.find(Q + 'NamespaceUris')]
    if len(set(uris)) != len(uris) or uris.count(PLANT_URI) != 1:
        raise ValueError('Expected unique namespaces and exactly one PlantSCADA.OPCUA.Browse URI')
    plant = uris.index(PLANT_URI)
    for required in root.findall(Q + 'Models/' + Q + 'Model/' + Q + 'RequiredModel'):
        if required.get('ModelUri') not in (UA_URI, PLANT_URI):
            raise ValueError(f'Unsupported required model dependency: {required.get("ModelUri")}')
    aliases_el = root.find(Q + 'Aliases')
    aliases = {}
    for e in aliases_el:
        if not e.get('Alias') or e.get('Alias') in aliases:
            raise ValueError('Duplicate or missing alias name')
        aliases[e.get('Alias')] = e.text or ''

    def resolve(value):
        visited = set()
        while value in aliases:
            if value in visited:
                raise ValueError('Cyclic NodeId aliases')
            visited.add(value)
            value = aliases[value]
        return parse_id(value)

    def key(value):
        return resolve(value)[0]

    def remap(value):
        _, ns, identifier = resolve(value)
        if ns >= len(uris):
            raise ValueError(f'Namespace index outside source table: {value}')
        if ns not in (0, plant):
            raise ValueError(f'Unsupported namespace dependency {uris[ns]!r}: {value}')
        # Aliases retain their spelling; their definitions are remapped separately.
        if value in aliases:
            return value
        return ('ns=1;' if ns == plant else '') + identifier

    def browse_name(value):
        match = re.fullmatch(r'(?:(\d+):)?(.*)', value, re.DOTALL)
        ns = int(match[1] or 0)
        if ns not in (0, plant):
            raise ValueError(f'Unsupported BrowseName namespace: {value}')
        return f'{1 if ns == plant else 0}:{match[2]}'

    nodes = {}
    for e in root:
        if e.get('NodeId') is None:
            if e.tag not in {Q + t for t in ('NamespaceUris', 'Models', 'Aliases')}:
                raise ValueError(f'Unsupported NodeSet section: {e.tag}')
            continue
        node_key = key(e.get('NodeId'))
        if resolve(node_key)[1] >= len(uris):
            raise ValueError(f'Namespace index outside source table: {node_key}')
        if node_key in nodes:
            raise ValueError(f'Duplicate NodeId: {node_key}')
        if e.tag not in (Q + 'UAObject', Q + 'UAVariable'):
            raise ValueError(f'Unsupported node class: {e.tag}')
        nodes[node_key] = e
    if not nodes:
        raise ValueError('Empty NodeSet')
    refs_path = Q + 'References/' + Q + 'Reference'
    parents, children = {}, {k: [] for k in nodes}
    for parent, e in nodes.items():
        for ref in e.findall(refs_path):
            direction = ref.get('IsForward', 'true').lower()
            if direction not in ('true', 'false', '0', '1'):
                raise ValueError('Invalid reference direction')
            if key(ref.get('ReferenceType')) in HIERARCHICAL and direction in ('true', '1'):
                child = key(ref.text or '')
                if child not in nodes:
                    raise ValueError(f'Missing hierarchy target: {child}')
                if child in parents:
                    raise ValueError(f'Duplicate edge or multiple parents: {child}')
                parents[child] = parent
                children[parent].append(child)
    candidates = [k for k in nodes if k not in parents and
                  nodes[k].get('BrowseName', '').split(':', 1)[-1] == 'BrowseProvider']
    if len(candidates) != 1:
        raise ValueError('Expected one BrowseProvider root; use the original complete export')
    provider = candidates[0]
    if len(children[provider]) != 1:
        raise ValueError('Expected exactly one project wrapper beneath BrowseProvider')
    project = children[provider][0]
    if resolve(project)[1] != plant:
        raise ValueError('Project wrapper must belong to the Plant SCADA namespace')
    if any(nodes[k].tag != Q + 'UAObject' for k in (provider, project)):
        raise ValueError('Wrapper nodes must be objects')
    prefix = nodes[project].get('BrowseName', '').split(':', 1)[-1].lstrip('#')
    if not prefix or not children[project]:
        raise ValueError('Missing project name or project children')
    seen, pending = set(), [provider]
    while pending:
        node = pending.pop()
        if node in seen:
            raise ValueError('Cycle in hierarchy')
        seen.add(node)
        pending.extend(children[node])
    if seen != set(nodes):
        raise ValueError('Nodes outside BrowseProvider or disconnected hierarchy')
    removed = {provider, project}
    promoted = set(children[project])
    retained = {k: e for k, e in nodes.items() if k not in removed}
    mapping = {k: remap(e.get('NodeId')) for k, e in retained.items()}
    if len({parse_id(v)[0] for v in mapping.values()}) != len(mapping):
        raise ValueError('NodeId collision after remapping')
    # Retained application nodes must belong to the detected Plant namespace.
    for k in retained:
        if resolve(k)[1] != plant:
            raise ValueError(f'Unsupported application node namespace: {k}')

    def check_target(value):
        target, ns, identifier = resolve(value)
        remap(value)
        if ns == plant and target not in retained:
            raise ValueError(f'Unresolved or removed application target: {value}')
        if ns == 0 and not identifier.startswith('i='):
            raise ValueError(f'Unsupported nonstandard namespace-zero target: {value}')

    for k, e in retained.items():
        # Verify ParentNodeId agrees with actual captured containment before removal.
        if e.get('ParentNodeId') and key(e.get('ParentNodeId')) != parents[k]:
            raise ValueError(f'ParentNodeId conflicts with hierarchy: {k}')
        if e.tag == Q + 'UAObject' or k in promoted:
            e.attrib.pop('ParentNodeId', None)
        refs = e.find(Q + 'References')
        if refs is None:
            refs = ET.SubElement(e, Q + 'References')
        types = []
        for ref in list(refs):
            typ = key(ref.get('ReferenceType'))
            target = key(ref.text or '')
            inverse = ref.get('IsForward', 'true').lower() in ('false', '0')
            if typ in HIERARCHICAL:
                if inverse:
                    if target != parents[k]:
                        raise ValueError(f'Inverse hierarchy disagrees with forward parent: {k}')
                    if target in removed:
                        refs.remove(ref)
                        continue
                    child = k
                else:
                    child = target
                ref.set('ReferenceType', 'Organizes' if nodes[child].tag == Q + 'UAObject' else 'HasComponent')
            elif typ == 'i=40' and e.tag == Q + 'UAObject':
                # Do not silently erase an unresolved/custom type dependency.
                check_target(ref.text or '')
                types.append(ref)
                continue
            check_target(ref.text or '')
        if len(types) > 1:
            raise ValueError(f'Multiple object type definitions: {k}')
        if e.tag == Q + 'UAObject':
            for ref in types:
                refs.remove(ref)
            ET.SubElement(refs, Q + 'Reference', ReferenceType='HasTypeDefinition').text = 'i=61'
        if k in promoted:
            ns, name = browse_name(e.get('BrowseName', '')).split(':', 1)
            stripped = name.lstrip('#')
            if not stripped.startswith(prefix + '.'):
                raise ValueError(f'Top-level name does not match project {prefix!r}: {name}')
            e.set('BrowseName', f'{plant}:' + stripped[len(prefix) + 1:])
            for display in e.findall(Q + 'DisplayName'):
                value = display.text or ''
                for start in (prefix + '.', '#' + prefix + '.'):
                    if value.startswith(start):
                        display.text = value[len(start):]
                        break

    for name, value in (('Organizes', 'i=35'), ('HasComponent', 'i=47'), ('HasTypeDefinition', 'i=40')):
        if name in aliases and key(name) != value:
            raise ValueError(f'Conflicting alias {name}')
        if name not in aliases:
            ET.SubElement(aliases_el, Q + 'Alias', Alias=name).text = value
            aliases[name] = value
    for k in removed:
        root.remove(nodes[k])
    # Walk structured namespace-bearing fields. Opaque/custom values are refused.
    for e in root.iter():
        if not e.tag.startswith((Q, UAX)):
            raise ValueError(f'Unsupported custom XML payload: {e.tag}')
        local = e.tag.split('}')[-1]
        if local == 'ExtensionObject':
            raise ValueError('ExtensionObject values require explicit schema-aware remapping; use original layout')
        for attr in ID_ATTRIBUTES & e.attrib.keys():
            check_target(e.get(attr))
            e.set(attr, remap(e.get(attr)))
        if 'NamespaceIndex' in e.attrib:
            ns = int(e.get('NamespaceIndex'))
            if ns not in (0, plant):
                raise ValueError(f'Unsupported namespace index attribute: {ns}')
            e.set('NamespaceIndex', str(1 if ns == plant else 0))
        if any(e.get(attr) not in (None, '', '0') for attr in ('NamespaceUri', 'ServerIndex')):
            raise ValueError('ExpandedNodeId URI/server-index attributes are not supported')
        if 'BrowseName' in e.attrib:
            e.set('BrowseName', browse_name(e.get('BrowseName')))
        if e.tag in (Q + 'Reference', Q + 'Alias', UAX + 'Identifier'):
            check_target(e.text or '')
            e.text = remap(e.text or '')
        if local == 'NamespaceIndex':
            ns = int(e.text or '0')
            if ns not in (0, plant):
                raise ValueError(f'Unsupported structured namespace index: {ns}')
            e.text = str(1 if ns == plant else 0)
        if local in ('NamespaceUri', 'ServerIndex') and e.text not in (None, '', '0'):
            raise ValueError('ExpandedNodeId URI/server-index values are not supported')
    siblings = set()
    for k, e in retained.items():
        name = e.get('BrowseName', '')
        if not name.split(':', 1)[-1]:
            raise ValueError('Empty BrowseName')
        identity = (None if k in promoted else parents[k], name)
        if identity in siblings:
            raise ValueError(f'Sibling BrowseName collision: {name}')
        siblings.add(identity)
    table = root.find(Q + 'NamespaceUris')
    table.clear()
    ET.SubElement(table, Q + 'Uri').text = PLANT_URI
    models = root.find(Q + 'Models')
    models.clear()
    model = ET.SubElement(models, Q + 'Model', ModelUri=PLANT_URI)
    ET.SubElement(model, Q + 'RequiredModel', ModelUri=UA_URI)
    return dict(nodes=len(retained), folders=sum(e.tag == Q + 'UAObject' for e in retained.values()),
                variables=sum(e.tag == Q + 'UAVariable' for e in retained.values()),
                top_level_folders=len(promoted), removed_wrappers=sorted(removed),
                project_prefix=prefix, nodeid_mapping=mapping,
                note='Offline presentation only; source DataType decisions retained, not validated. Live binding not tested.')


def name_under_folder(name, folder):
    for separator in ('_', '.'):
        start = folder + separator
        if folder and name.startswith(start) and len(name) > len(start):
            return name[len(start):]
    return name


def direct_parameters(root, prefix):
    """Flatten nested leaf tag containers, retaining top-level and # group folders.

    Called after folder_layout has validated and normalized the complete tree.
    Variable identifier strings and data are unchanged; only presentation names
    and containment references change.
    """
    nodes = {e.get('NodeId'): e for e in root if e.get('NodeId')}
    aliases = {e.get('Alias'): e.text for e in root.find(Q + 'Aliases')}
    def ref_type(ref):
        return aliases.get(ref.get('ReferenceType'), ref.get('ReferenceType'))
    def inverse(ref):
        return ref.get('IsForward', 'true').lower() in ('false', '0')
    def references(e):
        return e.findall(Q + 'References/' + Q + 'Reference')
    parents, children = {}, {k: [] for k in nodes}
    for parent, e in nodes.items():
        for ref in references(e):
            if ref_type(ref) in HIERARCHICAL and not inverse(ref):
                child = ref.text
                if child not in nodes or child in parents:
                    raise ValueError('Missing child, duplicate edge or multiple parents in direct layout')
                parents[child] = parent
                children[parent].append(child)
    roots = set(nodes) - set(parents)
    removed = {k for k, e in nodes.items() if k not in roots and e.tag == Q + 'UAObject'
               and not e.get('BrowseName', '').split(':', 1)[-1].startswith('#')
               and children[k] and all(nodes[c].tag == Q + 'UAVariable' for c in children[k])}
    # Deleting a tag container must not silently discard unrelated references.
    for k in removed:
        for ref in references(nodes[k]):
            typ = ref_type(ref)
            if typ == 'i=40' and not inverse(ref):
                continue
            if typ in HIERARCHICAL and (
                    (inverse(ref) and ref.text == parents[k]) or
                    (not inverse(ref) and ref.text in children[k])):
                continue
            raise ValueError(f'Cannot flatten tag with non-containment reference: {k}')
    reparented = {child: parents[tag] for tag in removed for child in children[tag]}
    if any(value in removed for value in aliases.values()):
        raise ValueError('Alias refers to a tag folder selected for removal')
    for k, e in nodes.items():
        if k in removed:
            continue
        for attr in ID_ATTRIBUTES & e.attrib.keys():
            if e.get(attr) in removed and attr != 'ParentNodeId':
                raise ValueError(f'Reference to removed tag in {attr}: {k}')
        if e.get('ParentNodeId') in removed:
            if k not in reparented or e.get('ParentNodeId') != parents[k]:
                raise ValueError(f'Unexpected parent reference: {k}')
            e.set('ParentNodeId', reparented[k])
        refs = e.find(Q + 'References')
        if refs is not None:
            for ref in list(refs):
                if ref.text not in removed:
                    continue
                typ = ref_type(ref)
                if typ in HIERARCHICAL and not inverse(ref) and parents[ref.text] == k:
                    position = list(refs).index(ref)
                    for offset, child in enumerate(children[ref.text]):
                        replacement = ET.Element(Q + 'Reference', ReferenceType='HasComponent')
                        replacement.text = child
                        refs.insert(position + offset, replacement)
                    refs.remove(ref)
                elif typ in HIERARCHICAL and inverse(ref) and k in reparented and ref.text == parents[k]:
                    ref.text = reparented[k]
                    ref.set('ReferenceType', 'HasComponent')
                else:
                    raise ValueError(f'Non-containment reference to removed tag: {k}')
        for identifier in e.iter(UAX + 'Identifier'):
            if identifier.text in removed:
                raise ValueError(f'Value refers to a removed tag: {k}')
        for named in [e] + e.findall(Q + 'DisplayName'):
            value = named.get('BrowseName') if named is e else named.text
            if value is None:
                continue
            namespace, name = value.split(':', 1) if named is e else ('', value)
            for start in (prefix + '.', '#' + prefix + '.'):
                if name.startswith(start):
                    name = name[len(start):]
                    break
            if named is e:
                named.set('BrowseName', namespace + ':' + name)
            else:
                named.text = name
    for k in removed:
        root.remove(nodes[k])
    retained = {k: e for k, e in nodes.items() if k not in removed}
    # Remove the enclosing folder's redundant prefix only from variable names.
    proposed = {}
    counts = {}
    for k, e in retained.items():
        parent = reparented.get(k, parents.get(k))
        original = e.get('BrowseName', '')
        shortened = original
        if e.tag == Q + 'UAVariable' and parent in retained:
            namespace, name = original.split(':', 1)
            folder = retained[parent].get('BrowseName', '').split(':', 1)[-1]
            shortened = namespace + ':' + name_under_folder(name, folder)
        proposed[k] = shortened
        identity = parent, shortened
        counts[identity] = counts.get(identity, 0) + 1
    # Keep original names on collisions instead of producing duplicate siblings.
    original_names = {(reparented.get(k, parents.get(k)), e.get('BrowseName')): k for k, e in retained.items()}
    for k, e in retained.items():
        parent = reparented.get(k, parents.get(k))
        shortened = proposed[k]
        if (shortened == e.get('BrowseName') or counts[parent, shortened] != 1
                or original_names.get((parent, shortened), k) != k):
            continue
        folder = retained[parent].get('BrowseName', '').split(':', 1)[-1]
        e.set('BrowseName', shortened)
        for display in e.findall(Q + 'DisplayName'):
            if display.text:
                display.text = name_under_folder(display.text, folder)
    for k, e in retained.items():
        for value in [*(value for nested in e.iter() for value in nested.attrib.values()),
                      *(r.text for r in references(e))]:
            if value in removed:
                raise ValueError(f'Dangling reference after flattening: {k}')
    siblings = set()
    for k, e in retained.items():
        parent = reparented.get(k, parents.get(k))
        name = e.get('BrowseName', '')
        identity = parent, name
        if not name.split(':', 1)[-1] or identity in siblings:
            raise ValueError(f'Sibling BrowseName collision after flattening: {name}')
        siblings.add(identity)
    seen, pending = set(), list(roots)
    new_children = {k: [] for k in retained}
    for k, e in retained.items():
        for ref in references(e):
            if ref_type(ref) in HIERARCHICAL and not inverse(ref):
                new_children[k].append(ref.text)
    while pending:
        k = pending.pop()
        if k in seen or k not in retained:
            raise ValueError('Cycle, duplicate path or missing child after flattening')
        seen.add(k)
        pending.extend(new_children[k])
    if seen != set(retained):
        raise ValueError('Unreachable node after flattening')
    return dict(nodes=len(retained), folders=sum(e.tag == Q + 'UAObject' for e in retained.values()),
                variables=sum(e.tag == Q + 'UAVariable' for e in retained.values()),
                top_level_folders=len(roots), removed_tag_folders=sorted(removed),
                reparented_variables=reparented,
                note='Nested leaf tag folders flattened; top-level and # group folders retained. '
                     'All variable identifiers and data types retained. Optix import/live binding not tested.')


def format_file(source, output, layout='original'):
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output or source == Path(str(output) + '.audit.json'):
        raise ValueError('Output/audit must differ from source')
    data, report = transform(source.read_bytes(), layout)
    report['source'] = str(source)
    report['datatype_status'] = 'Source XML does not certify original attribute quality; retain its capture audit.'
    atomic_write(str(output) + '.audit.json', encode(report))
    atomic_write(output, data)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description='Format an existing XML file locally; no OPC UA connection')
    parser.add_argument('source')
    parser.add_argument('output')
    parser.add_argument('--layout', choices=LAYOUTS, default='original')
    args = parser.parse_args(argv)
    try:
        report = format_file(args.source, args.output, args.layout)
        print(f'Final XML created offline: {args.output}; layout={args.layout}; nodes={report.get("nodes", "unchanged")}')
        return 0
    except (ValueError, OSError, ET.ParseError) as exc:
        logging.error('Offline formatting stopped: %s', exc)
        return 1
