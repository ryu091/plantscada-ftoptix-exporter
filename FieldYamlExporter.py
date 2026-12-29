"""Export Plant SCADA tag variables as a paste-ready Optix YAML fragment."""
import argparse
import asyncio
from collections import Counter, deque
import json
import logging
import re
from time import perf_counter

from asyncua import ua

from NodeXmlExporterOptix_PlantSCADA import (
    FORBIDDEN, NodeXMLExporter, local_id, namespace_index, positive, positive_float,
)
from ResumeState import atomic_write
from OptixLayout import name_under_folder
from UaExportServices import ChunkClient, browse_many, read_many

LOG = logging.getLogger('plantscada_export')
BROWSE_LIMIT_ERRORS = (ua.uaerrors.BadTooManyOperations, ua.uaerrors.BadResponseTooLarge,
                       ua.uaerrors.BadEncodingLimitsExceeded, ua.uaerrors.BadNoContinuationPoints)


def field_suffix(identifier):
    prefix, separator, suffix = identifier.partition(':')
    return suffix if separator and prefix.isdecimal() else identifier


async def find_browse_provider(session, plant_ns):
    refs = (await browse_many(session, [ua.NodeId(ua.ObjectIds.ObjectsFolder)]))[0]
    roots = [ref.NodeId for ref in refs if ref.BrowseName.Name == 'BrowseProvider']
    roots = [node for node in roots if node.NamespaceIndex == plant_ns] or roots
    if len(roots) != 1:
        raise ValueError('Could not identify a unique Objects/BrowseProvider')
    return next(ref for ref in refs if ref.NodeId == roots[0])


async def discover_variables(session, plant_ns, args):
    root = (await find_browse_provider(session, plant_ns)).NodeId

    batch_size = args.browse_batch_size
    workers = args.browse_workers

    async def browse_batch(group):
        nonlocal batch_size
        try:
            return await asyncio.wait_for(browse_many(session, group), args.browse_timeout)
        except BROWSE_LIMIT_ERRORS:
            if len(group) == 1:
                raise
            middle = len(group) // 2
            batch_size = min(batch_size, middle)
            return await browse_batch(group[:middle]) + await browse_batch(group[middle:])

    pending = deque([root])
    seen = {local_id(root)} | FORBIDDEN
    variables = {}
    match = args.match.casefold()
    browsed = 0
    next_report = perf_counter() + 5
    while pending:
        width = batch_size
        groups = []
        for _ in range(workers):
            if not pending:
                break
            groups.append([pending.popleft() for _ in range(min(width, len(pending)))])
        results = await asyncio.gather(*(browse_batch(group) for group in groups), return_exceptions=True)
        for group, branches in zip(groups, results):
            if isinstance(branches, (TimeoutError, ua.uaerrors.BadTimeout)):
                if width == 1 and workers == 1:
                    raise TimeoutError(f'Browse timed out for {group[0].to_string()}') from branches
                LOG.warning('Browse timed out for batch starting at %s. Retrying with one node per request.',
                            group[0].to_string())
                batch_size = 1
                pending.extendleft(reversed(group))
                continue
            if isinstance(branches, BaseException):
                raise branches
            browsed += len(group)
            for refs in branches:
                for ref in refs:
                    node = ref.NodeId
                    if ref.NodeClass in (ua.NodeClass.Object, ua.NodeClass.View):
                        key = local_id(node)
                        if key not in seen:
                            seen.add(key)
                            pending.append(node)
                    elif (ref.NodeClass == ua.NodeClass.Variable and node.NamespaceIndex == plant_ns
                          and isinstance(node.Identifier, str)
                          and (not args.fields_only or node.Identifier.endswith('.Field'))
                          and match in node.Identifier.casefold()):
                        variables[local_id(node)] = node
        if any(isinstance(result, (TimeoutError, ua.uaerrors.BadTimeout)) for result in results):
            workers = 1
        if perf_counter() >= next_report:
            LOG.info('Browsed %d objects, %d queued, %d matching variables', browsed, len(pending), len(variables))
            next_report = perf_counter() + 5
    LOG.info('Browse complete: %d objects, %d matching variables', browsed, len(variables))
    return list(variables.values())


async def read_types(exporter, variables, plant_ns, progress=None, cache=None):
    args = exporter.args
    datatype = ua.AttributeIds.DataType
    attrs = (datatype, ua.AttributeIds.ValueRank)
    saved = {node: (cache.get(node.to_string(), 'attributes') or {}) if cache else {} for node in variables}
    pairs = [(node, attr) for node in variables for attr in attrs if attr not in saved[node]]
    reused = len(variables) * len(attrs) - len(pairs)

    def save_batch(group, values):
        touched = set()
        for (node, attr), value in zip(group, values):
            # Preserve usable type payloads on a bad status, but retry transient failures on resume.
            if value.StatusCode.is_good() or (
                    attr == datatype and checker.datatype_value(node, attr, value).StatusCode.is_good()):
                saved[node][attr] = value
                touched.add(node)
        if cache and touched:
            cache.put_many('attributes', ((node.to_string(), saved[node]) for node in touched))

    checker = ChunkClient(exporter.client, allow_bad_datatype=args.allow_bad_datatype,
                          plant_namespace=plant_ns)
    if progress is not None:
        progress(reused, len(variables) * len(attrs))
    values = await read_many(exporter.client.uaclient, pairs, args.read_batch_size,
                             policy=exporter.read_policy, label='variable types and ranks',
                             progress=(lambda done, total: progress(done + reused, total + reused)) if progress else None,
                             save_batch=save_batch if cache else None)
    for (node, attr), value in zip(pairs, values):
        saved[node][attr] = value
    rows = []
    for node in variables:
        type_value, rank = (saved[node][attr] for attr in attrs)
        type_value = checker.datatype_value(node, datatype, type_value)
        try:
            type_value.StatusCode.check()
        except ua.UaStatusCodeError as exc:
            hint = ''
            if not args.allow_bad_datatype:
                compatibility = ChunkClient(exporter.client, allow_bad_datatype=True, plant_namespace=plant_ns)
                if compatibility.datatype_value(node, datatype, type_value).StatusCode.is_good():
                    hint = (' The server supplied a built-in type despite the bad status. '
                            'To use that unverified type, enable "Allow bad DataType payloads" '
                            'in the GUI or pass --allow-bad-datatype on the command line, then retry.')
            raise ValueError(f'{node.to_string()} DataType: {type_value.StatusCode.name}.{hint}') from exc
        try:
            rank.StatusCode.check()
        except ua.UaStatusCodeError as exc:
            raise ValueError(f'{node.to_string()} ValueRank: {rank.StatusCode.name}.') from exc
        type_id = type_value.Value.Value
        if (not isinstance(type_id, ua.NodeId) or type_id.NamespaceIndex != 0
                or not isinstance(type_id.Identifier, int) or not 1 <= type_id.Identifier <= 21):
            raise ValueError(f'Unsupported DataType {type_id} for {node.to_string()}')
        if rank.Value.Value != -1:
            raise ValueError(f'Expected scalar ValueRank for {node.to_string()}, got {rank.Value.Value}')
        rows.append((node.Identifier, ua.ObjectIdNames[type_id.Identifier]))
    for key, issue in checker.datatype_exceptions.items():
        LOG.warning('Using unvalidated DataType for %s: %s', key, issue['status'])
    return rows


def yaml_fragment(rows, namespace, folder, zero_prefix):
    def plain_name(value):
        if (re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.;= -]*', value)
                and value == value.rstrip()
                and value.casefold() not in {'null', 'true', 'false', 'yes', 'no', 'on', 'off', 'y', 'n'}):
            return value
        return json.dumps(value, ensure_ascii=False)

    entries = []
    for identifier, datatype in sorted(rows):
        suffix = field_suffix(identifier)
        name = suffix.split('.', 1)[-1] if suffix.count('.') > 1 else suffix
        mapped = f'0:{suffix}' if zero_prefix and suffix != identifier else identifier
        entries.append((name_under_folder(name, folder), name, suffix, mapped, datatype))
    counts = Counter(name for name, *_ in entries)
    original_names = {original for _, original, *_ in entries}
    lines = [f'  - Name: {plain_name(folder)}', '    Type: FolderType', '    Children:']
    names = set()
    ids = set()
    for name, original, suffix, mapped, datatype in entries:
        if counts[name] > 1 or (name != original and name in original_names):
            name = original
        if name in names:
            name = suffix
        if name in names or mapped in ids:
            raise ValueError(f'Duplicate Optix name or ID for {mapped}. Narrow the export with --match.')
        names.add(name)
        ids.add(mapped)
        display = json.dumps({'LocaleId': 'en-US', 'Text': name}, ensure_ascii=False, separators=(',', ':'))
        node_id = f'ns={namespace};s={mapped}'
        quoted_id = "'" + node_id.replace("'", "''") + "'" if node_id.isprintable() else json.dumps(node_id)
        lines.extend([
            f'    - Name: {plain_name(f"ns={namespace};{name}")}',
            f'      Id: {quoted_id}',
            '      Type: BaseDataVariableType',
            f'      DataType: {datatype}',
            f'      DisplayName: {display}',
            '      Description: {"LocaleId":"en","Text":""}',
        ])
    return '\n'.join(lines) + '\n'


async def export(args):
    exporter = NodeXMLExporter(args, None)
    started = perf_counter()
    try:
        await exporter.connect()
        plant_ns = namespace_index(await exporter.client.get_namespace_array())
        LOG.info('Plant SCADA server namespace: %d. Output Optix namespace: %d.', plant_ns, args.optix_namespace)
        if args.field_id:
            variables = [ua.NodeId(identifier, plant_ns) for identifier in dict.fromkeys(args.field_id)]
            LOG.info('Reading %d known variable IDs directly', len(variables))
        else:
            variables = await discover_variables(exporter.client.uaclient, plant_ns, args)
        if not variables:
            raise ValueError('No Plant SCADA variables matched')
        rows = await read_types(exporter, variables, plant_ns)
        output = yaml_fragment(rows, args.optix_namespace, args.folder, args.zero_prefix)
        atomic_write(args.outputFile, output.encode('utf-8'))
        LOG.info('Exported %d variables to %s in %.1f seconds', len(rows), args.outputFile, perf_counter() - started)
    finally:
        if exporter.client is not None:
            await exporter.client.disconnect()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('serverUrl')
    parser.add_argument('outputFile')
    parser.add_argument('--optix-namespace', type=positive, required=True,
                        help='Project namespace index from an existing imported Plant SCADA tag')
    parser.add_argument('--folder', default='PlantSCADA', help='Local Optix folder name')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--match', default='', help='Case-insensitive substring of the remote variable identifier')
    selection.add_argument('--field-id', '--node-id', action='append', metavar='IDENTIFIER',
                           help='Exact server string identifier after s=, without ns= or s=. Repeat for multiple variables.')
    parser.add_argument('--fields-only', action='store_true', help='During discovery, select only .Field variables')
    parser.add_argument('--zero-prefix', action='store_true',
                        help='Use 0: instead of numeric browse handles, as in the verified TS02 mapping')
    parser.add_argument('-u', '--username', default='')
    parser.add_argument('-p', '--password', default='')
    parser.add_argument('--cert-dir', default='certs')
    parser.add_argument('--certificate')
    parser.add_argument('--private-key')
    parser.add_argument('--browse-workers', type=positive, default=4)
    parser.add_argument('--browse-batch-size', type=positive, default=16)
    parser.add_argument('--read-batch-size', type=positive, default=32)
    parser.add_argument('--browse-timeout', type=positive_float, default=20)
    parser.add_argument('--request-timeout', type=positive_float, default=30)
    parser.add_argument('--allow-bad-datatype', action='store_true',
                        help='Allow concrete built-in DataType payloads on Plant SCADA Bad, BadDeviceFailure, or Uncertain responses')
    args = parser.parse_args(argv)
    if bool(args.certificate) != bool(args.private_key):
        parser.error('--certificate and --private-key must be specified together')
    if args.field_id and any(not identifier or identifier.startswith(('ns=', 's='))
                             for identifier in args.field_id):
        parser.error('--node-id expects a string identifier without the ns= or s= prefix')
    if args.field_id and args.fields_only:
        parser.error('--fields-only applies to discovery and cannot be used with --node-id')
    args.export_workers = None
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('asyncua').setLevel(logging.WARNING)
    try:
        asyncio.run(export(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        LOG.error('YAML export failed (%s): %s', type(exc).__name__, exc)
        return 1
    return 0
