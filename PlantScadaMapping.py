"""Project-local OPC UA reference evidence. No server identifiers are generated."""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation


BUILTINS = {f'i={n}': name for n, name in enumerate(
    'Boolean SByte Byte Int16 UInt16 Int32 UInt32 Int64 UInt64 Float Double String '
    'DateTime Guid ByteString XmlElement NodeId ExpandedNodeId StatusCode QualifiedName '
    'LocalizedText Structure DataValue BaseDataType DiagnosticInfo'.split(), 1)}
BASE_TYPES = dict(DIGITAL='Boolean', INT='Int16', UINT='UInt16', LONG='Int32',
                  ULONG='UInt32', REAL='Float', STRING='String')


def resolve_type(value, aliases):
    if not value:
        return None
    identifier = aliases.get(value, value).removeprefix('ns=0;')
    return BUILTINS.get(identifier, identifier)


def scale_class(tag):
    cells = [tag.get(k, '').strip() for k in ('RAW_ZERO', 'RAW_FULL', 'ENG_ZERO', 'ENG_FULL')]
    if not any(cells):
        return 'none'
    try:
        values = [Decimal(s) if s else None for s in cells]
    except InvalidOperation:
        return 'invalid'
    if any(v is not None and not v.is_finite() for v in values):
        return 'invalid'
    rz, rf, ez, ef = values
    if rz is not None and rz == rf:
        return 'invalid'
    if None in values:
        if rz == 0 and ez is None and rf is not None and ef is not None:
            return 'blank_eng_zero_same_full' if rf == ef else 'blank_eng_zero_different_full'
        return 'incomplete'
    return 'identity' if (rz, rf) == (ez, ef) else 'changed'


def profile_type(kind, scale):
    """Configured scalar mapping, checked against declared types where available."""
    if scale in ('none', 'identity'):
        return BASE_TYPES.get(kind)
    if scale == 'changed' and kind in BASE_TYPES and kind not in ('DIGITAL', 'STRING'):
        return 'Double'
    return None


def analyse(tags, check):
    rows = {}
    for tag in tags:
        key = tag['CLUSTER'] + '.' + tag['NAME']
        if (tag['CLUSTER'] and tag['NAME'] and tag['TYPE'] and key not in check['duplicates']):
            rows[key] = tag
    profiles, devices = {}, {}
    coverage, property_types = Counter(), defaultdict(Counter)
    statuses, checks, identifiers = Counter(), Counter(), Counter()
    results = {}
    for key, row in sorted(rows.items()):
        entries = check['observations'].get(key, {})
        properties = defaultdict(set)
        field_ids, prefixes = set(), set()
        for entry in entries.values():
            prefixes.update(entry['prefixes'])
            for stem, props in entry['identifiers'].items():
                if 'Field' in props:
                    field_ids.add(stem + '.Field')
                for suffix, value in props.items():
                    properties[suffix].add(value)
        for suffix, types in properties.items():
            coverage[suffix] += 1
            for value in types:
                property_types[suffix][value or 'unspecified'] += 1
        kind = row['TYPE'].strip().upper()
        scale = scale_class(row)
        group = kind + '/' + scale
        profile = profiles.setdefault(group, dict(observed=Counter(), status=Counter()))
        device = devices.setdefault(row['CLUSTER'], {}).setdefault(row['UNIT'], Counter())
        fields = properties.get('Field', set())
        declared = None
        if not entries:
            status = 'no_reference'
        elif not fields:
            status = 'absent'
        elif len(fields) > 1:
            status = 'conflicting'
        elif None in fields:
            status = 'unspecified'
        else:
            declared = next(iter(fields))
            status = 'observed'
            profile['observed'][declared] += 1
        statuses[status] += 1
        profile['status'][status] += 1
        device[status] += 1
        proposal = profile_type(kind, scale)
        if not declared or not proposal:
            outcome = 'insufficient_evidence'
        else:
            outcome = 'agree' if declared == proposal else 'disagree'
        checks[outcome] += 1
        if len(prefixes) > 1:
            identifiers['multiple_prefixes'] += 1
        elif prefixes:
            identifiers['single_prefix' if '' not in prefixes else 'no_prefix'] += 1
        # Test simple correlation theories without turning them into NodeId rules.
        for attr in ('record', 'OID', 'REF1', 'REF2'):
            raw = str(row.get(attr, '')).strip()
            try:
                number = int(raw, 16 if raw.lower().startswith('0x') else 10)
            except ValueError:
                continue
            for prefix in prefixes:
                if prefix:
                    identifiers[attr + '_comparisons'] += 1
                    if number == int(prefix):
                        identifiers[attr + '_matches'] += 1
        results[key] = dict(source=[row['project'], row['record']], profile=group, field_status=status,
                            declared_type=declared, profile_check=outcome,
                            field_ids=sorted(field_ids), prefixes=sorted(prefixes),
                            valid_present='Valid' in properties,
                            valid_same_type=properties.get('Valid') == fields if fields and 'Valid' in properties else None)
    for group, profile in profiles.items():
        observed = profile['observed']
        profile['hypothesis'] = profile_type(*group.rsplit('/', 1))
        profile['consistent_observation'] = (
            next(iter(observed)) if len(observed) == 1 and not profile['status']['conflicting'] else None)
    for result in results.values():
        if result['field_status'] == 'absent':
            profile = profiles[result['profile']]
            # A missing declaration cannot establish that the server exposes this node.
            if profile['hypothesis'] and profile['hypothesis'] == profile['consistent_observation']:
                result['candidate_only'] = profile['hypothesis']
                result['supporting_tags'] = profile['observed'][profile['hypothesis']]
    return dict(namespace_uri=check['namespace_uri'], field_status=statuses, profile_checks=checks,
                profiles=profiles, devices=devices, property_coverage=coverage, property_types=property_types,
                identifier_counts=identifiers, tags=results)
