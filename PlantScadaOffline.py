"""Read Plant SCADA project DBFs and compare configured tags with saved NodeSets."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import sys
from PlantScadaMapping import analyse, resolve_type
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent
NS = '{http://opcfoundation.org/UA/2011/03/UANodeSet.xsd}'
URI = 'PlantSCADA.OPCUA.Browse'
TABLES = {
    'include': 'NAME', 'variable': 'NAME CLUSTER TYPE UNIT ADDR EQUIP ITEM TAGGENLINK',
    'cluster': 'NAME', 'units': 'NAME SERVER', 'equip': 'NAME CLUSTER TYPE',
    'eqtype': 'NAME TEMPLATE', 'scanner': 'NAME CLUSTER',
}


def read_dbf(path, encoding='ascii', progress=None):
    """Support the character-only 0x03 tables used by this project. Never open indexes."""
    before = path.stat()
    with path.open('rb') as stream:
        header = stream.read(32)
        if len(header) != 32 or header[0] != 3:
            raise ValueError(f'{path}: expected a dBASE III table without memo fields')
        count, start, width = struct.unpack_from('<IHH', header, 4)
        if start < 65 or before.st_size not in (start + count * width, start + count * width + 1):
            raise ValueError(f'{path}: invalid file length or record count')
        descriptors = stream.read(start - 32)
        fields = {}
        for pos in range(0, len(descriptors), 32):
            d = descriptors[pos:pos+32]
            if d.startswith(b'\r'):
                break
            if len(d) != 32 or d[11] != ord('C') or not d[16] or d[17]:
                raise ValueError(f'{path}: unsupported field at {pos + 32}')
            name = d[:11].split(b'\0')[0].decode('ascii').upper()
            if not name or name in fields:
                raise ValueError(f'{path}: invalid field name {name!r}')
            fields[name] = d[16]
        else:
            raise ValueError(f'{path}: missing DBF terminator')
        if sum(fields.values()) + 1 != width:
            raise ValueError(f'{path}: invalid field widths')
        rows, deleted = [], []
        for number in range(1, count + 1):
            if progress and number % 512 == 1:
                progress(f'Reading {path.parent.name} / {path.name} · {number:,} / {count:,}')
            data = stream.read(width)
            if len(data) != width or data[:1] not in (b' ', b'*'):
                raise ValueError(f'{path}: invalid record {number}')
            if data[:1] == b'*':
                deleted.append(number)
                continue
            row = {'record': number}
            offset = 1
            for name, size in fields.items():
                raw = data[offset:offset+size].rstrip(b' \0')
                try:
                    row[name] = raw.decode(encoding)
                except UnicodeDecodeError as exc:
                    raise ValueError(f'{path}: record {number} {name}: check --encoding ({exc})') from exc
                offset += size
            rows.append(row)
        if stream.read(2) not in (b'', b'\x1a'):
            raise ValueError(f'{path}: unexpected trailing bytes')
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f'{path}: changed during read')
    return rows, dict(records=count, active=len(rows), deleted=deleted, fields=fields,
                      language_driver=header[29], record_bytes=width)


def catalogue(project, encoding='ascii', progress=None):
    base = project.resolve().parent
    projects, issues, tables = {}, [], defaultdict(list)

    def visit(folder, ancestors):
        folder = folder.resolve()
        if folder.parent != base or not folder.is_dir():
            raise ValueError(f'Unresolved or external include: {folder}')
        if folder in ancestors:
            raise ValueError(f'Include cycle: {ancestors + [folder]}')
        if folder.name in projects:
            return
        info = projects[folder.name] = {'tables': {}, 'includes': []}
        for table, required in TABLES.items():
            path = folder / (table + '.DBF')
            if not path.exists() and table not in ('include', 'variable'):
                issues.append(f'Missing supporting table: {path}')
                continue
            rows, meta = read_dbf(path, encoding, progress)
            missing = set(required.split()) - meta['fields'].keys()
            if missing:
                raise ValueError(f'{path}: missing fields {sorted(missing)}')
            info['tables'][table] = meta
            for row in rows:
                row['project'] = folder.name
                if table == 'include':
                    name = row['NAME'].strip()
                    if not name or Path(name).name != name or name in ('.', '..'):
                        raise ValueError(f'{path}: invalid include {name!r}')
                    if name in info['includes']:
                        issues.append(f'{folder.name}: repeated include {name}')
                    info['includes'].append(name)
                else:
                    tables[table].append(row)
        for name in info['includes']:
            visit(base / name, ancestors + [folder])

    visit(project, [])
    indexes = defaultdict(list)
    for table in ('cluster', 'scanner', 'equip', 'units', 'eqtype'):
        for row in tables[table]:
            indexes[table, row['NAME'].casefold()].append(row)
    tags = tables['variable']
    for tag in tags:
        links = tag['links'] = {}

        def link(table, name):
            if not name:
                return
            matches = indexes[table, name.casefold()]
            if table in ('equip', 'scanner'):
                matches = [r for r in matches if r['CLUSTER'].casefold() == tag['CLUSTER'].casefold()]
            if len(matches) != 1:
                issues.append(f"{tag['NAME']}: {len(matches)} matches for {table} {name}")
                return
            row = matches[0]
            links[table] = [row['project'], row['record']]
            return row

        link('cluster', tag['CLUSTER'])
        unit = link('units', tag['UNIT'])
        if unit:
            link('scanner', unit['SERVER'])
        equipment = link('equip', tag['EQUIP'])
        if equipment:
            definition = link('eqtype', equipment['TYPE'])
            if definition:
                template = definition['TEMPLATE']
                links['template'] = template
                if not template or Path(template).name != template or not (
                        base / definition['project'] / template).is_file():
                    issues.append(f"{tag['NAME']}: missing or external template {template!r}")
        if tag['TAGGENLINK']:
            links['generation_source'] = tag['TAGGENLINK']
    # Do not export device connection strings or unrelated security configuration.
    support = {}
    for table, keys in {'cluster': 'NAME', 'scanner': 'NAME CLUSTER', 'units': 'NAME SERVER PROTOCOL',
                        'equip': 'NAME CLUSTER TYPE IODEVICE TAGPREFIX', 'eqtype': 'NAME TEMPLATE'}.items():
        support[table] = [{k: r.get(k) for k in ('project record ' + keys).split()} for r in tables[table]]
    return dict(projects=projects, issues=issues, tags=tags, supporting=support, encoding=encoding)


def compare(tags, files, uri=URI, capture=None, progress=None):
    configured, observations = Counter(), defaultdict(dict)
    invalid, sources, unparsed = [], {}, []
    for tag in tags:
        if not tag['NAME'] or not tag['CLUSTER'] or not tag['TYPE']:
            invalid.append([tag['project'], tag['record']])
        else:
            configured[tag['CLUSTER'] + '.' + tag['NAME']] += 1
    for path in files:
        if progress:
            progress('Reading ' + path.name)
        counts = Counter()
        aliases, parents = {}, defaultdict(set)
        labels, attributes = {}, {}
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            stream.seek(0)
            events = ET.iterparse(stream, events=('start', 'end'))
            _, root = next(events)
            if root.tag != NS + 'UANodeSet':
                raise ValueError(f'{path}: expected a NodeSet')
            namespaces = ['http://opcfoundation.org/UA/']
            for event, node in events:
                if event != 'end':
                    continue
                if node.tag == NS + 'NamespaceUris':
                    namespaces.extend(u.text for u in node.findall(NS + 'Uri'))
                if node.tag == NS + 'Aliases':
                    aliases.update({a.get('Alias'): (a.text or '').strip() for a in node.findall(NS + 'Alias')})
                if node.tag == NS + 'UAObject':
                    labels[node.get('NodeId')] = node.get('BrowseName', '').partition(':')[2]
                    for ref in node.iter(NS + 'Reference'):
                        kind = ref.get('ReferenceType')
                        if (aliases.get(kind, kind) in ('HasComponent', 'HasChild', 'HasProperty',
                                                        'Organizes', 'i=47', 'i=34', 'i=46', 'i=35')
                                and ref.get('IsForward', 'true') not in ('false', '0')):
                            parents[ref.text].add(node.get('NodeId', ''))
                if node.tag == NS + 'UAVariable':
                    counts['variables'] += 1
                    if progress and counts['variables'] % 2048 == 0:
                        progress(f"Reading {path.name} · {counts['variables']:,} variables")
                    ident = node.get('NodeId', '')
                    match = re.fullmatch(r'ns=(\d+);s=(?:(\d+):)?(.+)\.([^.]+)', ident)
                    if not match or int(match[1]) >= len(namespaces) or namespaces[int(match[1])] != uri:
                        unparsed.append([path.name, ident])
                    else:
                        _, prefix, key, suffix = match.groups()
                        entry = observations[key].setdefault(path.name, {'prefixes': set(), 'properties': {},
                                                                         'identifiers': {}})
                        entry['prefixes'].add(prefix or '')
                        stem = ident.rsplit('.', 1)[0]
                        props = entry['identifiers'].setdefault(stem, {})
                        if suffix in props:
                            raise ValueError(f'{path}: repeated property {key}.{suffix}')
                        props[suffix] = resolve_type(node.get('DataType'), aliases)
                        if capture is not None:
                            attributes[ident] = {k: node.get(k) for k in (
                                'ValueRank', 'ArrayDimensions', 'AccessLevel', 'UserAccessLevel') if k in node.attrib}
                        summary = entry['properties']
                        if suffix in summary and summary[suffix] != props[suffix]:
                            summary[suffix] = None
                        else:
                            summary[suffix] = props[suffix]
                        if node.get('ParentNodeId'):
                            parents[ident].add(node.get('ParentNodeId'))
                        counts[suffix] += 1
                    root.clear()
                if node.tag.startswith(NS + 'UA'):
                    node.clear()
            if uri not in namespaces or not counts['variables']:
                raise ValueError(f'{path}: no variables or missing namespace {uri}')
        for entries in observations.values():
            if path.name in entries:
                entry = entries[path.name]
                entry['field_parents'] = {stem: sorted(parents.get(stem + '.Field', ()))
                                          for stem, props in entry['identifiers'].items() if 'Field' in props}
        sources[path.name] = dict(sha256=digest, counts=counts, namespaces=namespaces, aliases=aliases)
        if capture is not None:
            capture[path.name] = (attributes, parents, labels)
    missing = sorted(configured.keys() - observations.keys())
    extra = sorted(observations.keys() - configured.keys())
    conflicts, prefixes, types = {}, {}, Counter()
    absent = {s: [] for s in ('Field', 'Valid', 'Canonical Data Type')}
    for key, entries in sorted(observations.items()):
        values = defaultdict(set)
        ids = set()
        for entry in entries.values():
            ids.update(entry['prefixes'])
            entry['prefixes'] = sorted(entry['prefixes'])
            for props in entry['identifiers'].values():
                for suffix, datatype in props.items():
                    values[suffix].add(datatype)
        if len(ids) > 1:
            prefixes[key] = sorted(ids)
        for suffix in absent:
            if suffix not in values:
                absent[suffix].append(key)
        for suffix, choices in values.items():
            if len(choices) > 1:
                conflicts[key + '.' + suffix] = sorted(map(str, choices))
            elif suffix == 'Field':
                types[next(iter(choices)) or 'unspecified'] += 1
    duplicates = {key: n for key, n in configured.items() if n > 1}
    return dict(namespace_uri=uri, names_match=not (missing or extra or invalid or duplicates or unparsed),
                configured=len(configured), observed=len(observations), sources=sources,
                missing=missing, unexpected=extra, duplicates=duplicates, invalid=invalid,
                unparsed=unparsed, absent_properties=absent, multiple_prefixes=prefixes,
                field_types=types, conflicting_types=conflicts, observations=observations)


def read_references(tags, folder, uri, capture, verify=False, progress=None):
    files = sorted(folder.glob('*.xml'))
    if not files:
        raise ValueError('No reference XML files found')
    check = compare(tags, files, uri, capture, progress)
    if verify:
        expected = json.loads((folder / 'SHA256.json').read_text(encoding='utf-8'))
        if expected != {name: source['sha256'] for name, source in check['sources'].items()}:
            raise ValueError('Reference set changed. Check XML filenames and SHA-256 hashes.')
    return check


def choose_project(parent, current=''):
    """Start at the selected project's siblings or the newest installed project root."""
    from tkinter import filedialog

    options = {}
    selected = Path(current.strip())
    if current.strip() and selected.is_dir():
        start = selected.parent if (selected / 'variable.DBF').is_file() else selected
    else:
        program_data = Path(os.environ.get('ProgramData', r'C:\ProgramData'))
        roots = (p for p in program_data.glob('AVEVA Plant SCADA*/User') if p.is_dir())
        start = max(roots, key=lambda p: tuple(map(int, re.findall(r'\d+', p.parent.name))), default=None)
    if start is not None:
        options['initialdir'] = str(start)
    return filedialog.askdirectory(parent=parent, mustexist=True,
                                   title='Select Plant SCADA project containing variable.DBF', **options)


def select_folders(optix=False):
    from tkinter import Tk, filedialog, messagebox
    window = Tk()
    window.withdraw()
    try:
        project = choose_project(window)
        if not project:
            return None
        if optix:
            use_xml = messagebox.askyesnocancel('Offline Optix export',
                'Use saved OPC UA XML files for server addresses?\n\n'
                'Yes — choose the matching reference folder.\n'
                'No — build an engineering draft with placeholder addresses only.', parent=window)
            if use_xml is None:
                return None
            if not use_xml:
                return Path(project), None
        references = filedialog.askdirectory(parent=window, mustexist=True,
                                             title='Select the matching OPC UA NodeSet XML folder')
        return (Path(project), Path(references)) if references else None
    finally:
        window.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path, nargs='?')
    parser.add_argument('--choose', action='store_true', help='Pick project and reference folders')
    parser.add_argument('--optix', action='store_true', help='Write Optix NodeSet and review CSV')
    parser.add_argument('--references', type=Path, help='Directory of Plant SCADA NodeSet XML files')
    parser.add_argument('--namespace-uri', default=URI, help='Browse namespace URI in reference XML')
    parser.add_argument('--verify-copies', action='store_true', help='Require the original SHA256.json reference set')
    parser.add_argument('--encoding', default='ascii', help='Explicit DBF text encoding for non-ASCII data')
    args = parser.parse_args()
    if args.choose:
        if args.project or args.references:
            parser.error('--choose replaces both folder arguments')
        folders = select_folders(args.optix)
        if not folders:
            return 0
        args.project, args.references = folders
        if args.references:
            args.verify_copies |= (args.references / 'SHA256.json').is_file()
    if not args.project:
        parser.error('provide a project folder or --choose')
    if args.verify_copies and not args.references:
        parser.error('--verify-copies requires --references')
    result = catalogue(args.project, args.encoding)
    tags = result['tags']
    print(f"{len(tags):,} active records across {len(result['projects'])} projects")
    print('Configured types:', dict(Counter(t['TYPE'] for t in tags)))
    print('Project warnings:', len(result['issues']))
    status = 0
    capture = {} if args.optix else None
    check = None
    if args.references:
        check = read_references(tags, args.references, args.namespace_uri, capture, args.verify_copies)
        if args.verify_copies:
            print('Reference copies verified')
        print(f"{len(check['sources'])} XML files, {check['observed']:,} reference names, "
              f"{len(check['missing'])} missing, {len(check['unexpected'])} unexpected")
        print('Exact cluster/tag name comparison:', 'PASS' if check['names_match'] else 'FAIL')
        print('Absent properties:', {k: len(v) for k, v in check['absent_properties'].items()})
        print('Multiple prefixes:', len(check['multiple_prefixes']), 'Type conflicts:', len(check['conflicting_types']))
        print('Field types:', dict(check['field_types']))
        mapping = analyse(tags, check)
        print('Field evidence:', dict(mapping['field_status']))
        print('Scale profile checks:', dict(mapping['profile_checks']))
        status = int(not check['names_match'] or bool(check['conflicting_types'])
                     or bool(mapping['profile_checks']['disagree']))
    output = ROOT / 'offline-results' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    if output.resolve().is_relative_to(args.project.resolve().parent):
        raise ValueError('Keep exporter results outside the Plant SCADA User directory')
    output.mkdir(parents=True)
    if args.optix:
        from OfflineOptix import export
        summary = export(output, args.project.resolve().name, tags, check, capture)
        print('Optix:', summary)
        status = max(status, int(bool(summary['excluded'])))
    reports = {'catalogue': result}
    if args.references:
        reports['mapping'] = mapping
        reports['observations'] = check.pop('observations')
        reports['validation'] = check
    for name, report in reports.items():
        with (output / (name + '.json')).open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
    print('Reports:', output)
    if args.choose and args.optix and sys.platform == 'win32':
        import os
        os.startfile(output)
    return status


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, LookupError, ET.ParseError) as error:
        sys.exit(f'Offline read failed: {error}')
