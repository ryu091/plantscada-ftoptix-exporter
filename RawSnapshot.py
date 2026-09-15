"""Secure resumable metadata capture, followed by strictly offline Optix XML."""
import argparse
import asyncio
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import xml.etree.ElementTree as ET
from urllib.parse import quote

from asyncua import ua
from MetadataCache import MetadataCache
from NodeXmlExporterOptix_PlantSCADA import (
    NodeXMLExporter, parser as connection_parser, branch_signature, local_id, FORBIDDEN, positive,
    namespace_index)
from ResumeState import ResumeStore, SCHEMA, VERSION, atomic_write, digest, encode, merge_chunks
from SessionBrowseRestore import SessionBrowseRestore, RestoredSession
from UaExportServices import ChunkClient
from XmlExporterOptix import XmlExporter
from OptixLayout import LAYOUTS, LAYOUT_VERSION, transform

LOG = logging.getLogger('plantscada_export')


class OfflineSession:
    async def read(self, params):
        raise RuntimeError('Snapshot lacks required attribute data; offline conversion never contacts a server')

    async def browse(self, params):
        raise RuntimeError('Snapshot lacks required reference data; offline conversion never contacts a server')

    async def browse_next(self, params):
        raise RuntimeError('Snapshot lacks continuation data')


def publish_snapshot(cache, state, path):
    ids = sorted(state['discovered'])
    if not state['browse_complete'] or state['pending'] or not ids:
        raise ValueError('Cannot publish an incomplete browse snapshot')
    bad = {}
    for key in ids:
        kinds = ('attributes', 'references', 'parents')
        if state.get('options', {}).get('workflow') == 'raw-snapshot-v2-one-pass':
            kinds += ('children',)
        for kind in kinds:
            record = cache.get(key, kind)
            if record is None:
                raise ValueError(f'Snapshot incomplete: {key}, {kind}')
            if kind == 'attributes':
                for attr, value in record.items():
                    if not value.StatusCode.is_good():
                        name = value.StatusCode.name
                        bad[name] = bad.get(name, 0) + 1
    manifest = dict(format='OptixRawSnapshot', schema=1, ids=ids,
                    identity=state['identity'], bad_attribute_counts=bad,
                    capture_complete=True, values_captured=False)
    payload = encode(manifest)
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staging = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(staging)) as db:
            cache.db.backup(db)
            db.execute('CREATE TABLE snapshot (payload BLOB NOT NULL, sha256 TEXT NOT NULL)')
            db.execute('INSERT INTO snapshot VALUES (?,?)', (payload, digest(payload)))
            db.commit()
        with open(staging, 'r+b') as stream:
            os.fsync(stream.fileno())
        os.replace(staging, path)
        if os.name != 'nt':
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if os.path.exists(staging):
            os.unlink(staging)
    return manifest


def open_snapshot(path):
    path = Path(path).resolve(strict=True)
    uri = path.as_uri()
    if str(path).startswith('\\\\'):
        uri = 'file://' + quote(path.as_posix(), safe='/:')
    db = sqlite3.connect(uri + '?mode=ro', uri=True)
    try:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('Raw snapshot SQLite integrity check failed')
        rows = db.execute('SELECT payload,sha256 FROM snapshot').fetchall()
        if len(rows) != 1 or digest(rows[0][0]) != rows[0][1]:
            raise ValueError('Raw snapshot manifest checksum failed')
        manifest = json.loads(rows[0][0])
        ids = manifest['ids']
        if (manifest.get('format') != 'OptixRawSnapshot' or manifest.get('schema') != 1
                or not manifest.get('capture_complete') or not ids or len(set(ids)) != len(ids)
                or set(ids) & FORBIDDEN):
            raise ValueError('Invalid/incomplete raw snapshot manifest')
        table = manifest['identity']['namespace_table']
        if (not table or table[0] != 'http://opcfoundation.org/UA/' or len(table) != len(set(table))
                or namespace_index(table) != manifest['identity']['plant_index']):
            raise ValueError('Invalid snapshot namespace identity')
        cache = MetadataCache.__new__(MetadataCache)
        cache.db = db
        # Validate even on resume when all XML chunks already exist. No missing
        # record may be reconstructed through a live-session fallback.
        missing = db.execute("SELECT node FROM records WHERE kind='attributes'").fetchall()
        if not set(ids) <= {row[0] for row in missing}:
            raise ValueError('Raw snapshot incomplete: missing attributes records')
        for node in ids:
            for kind in ('attributes', 'references', 'parents'):
                if cache.get(node, kind) is None:
                    raise ValueError(f'Raw snapshot incomplete: {node}, {kind}')
        return cache, manifest
    except Exception:
        db.close()
        raise


class RawCapture(NodeXMLExporter):
    async def connect(self):
        # Capture must only reuse a certificate; never invoke certificate generation.
        if self.args.certificate:
            pair = (Path(self.args.certificate), Path(self.args.private_key))
        else:
            pair = self._certificate_paths(self.args.cert_dir)
        if not all(Path(p).is_file() for p in pair):
            raise ValueError('Existing certificate/key required; specify --cert-dir or --certificate/--private-key')
        return await super().connect()

    async def check_cluster(self):
        root = self.state['identity']['root']
        if getattr(self, 'guard_exporter', None) is None:
            # Root browsing resets materialized descendants in Plant SCADA.
            # Never perform this check through the data-capture session.
            self.guard_exporter = RawCapture(self.args, None)
            await self.guard_exporter.connect()
        refs = (await self.guard_exporter.browse_group([root]))[0]
        if branch_signature(refs) != self.state['identity']['root_branch']:
            raise RuntimeError('BrowseProvider cluster disappeared or changed; current batch remains pending. Restart the project before resuming.')

    async def capture_queue(self):
        state = self.state
        discovered = set(state['discovered'])
        while state['pending']:
            width = min(self.args.browse_workers, self.export_workers)
            keys = state['pending'][:width]
            if self.session_restore is not None:
                await self.session_restore.ensure(keys)
            await self.check_cluster()
            results = await asyncio.gather(*(self.browse_group([key]) for key in keys), return_exceptions=True)
            failure = next((r for r in results if isinstance(r, BaseException)), None)
            if failure is not None:
                raise failure
            branches = [r[0] for r in results]
            # Metadata remains tentative in memory until the end-of-batch guard.
            owner = ChunkClient(self.client, parent_ids=self.parent_ids, read_policy=self.read_policy,
                node_classes=self.node_classes, workers=width,
                hierarchical_types=self.hierarchical_types, capture_raw=True)
            await owner.prepare(keys, self.args.read_batch_size, self.args.browse_batch_size)
            await self.check_cluster()
            records = []
            for key, refs in zip(keys, branches):
                records.extend([
                    (key, 'attributes', {attr: value for (node, attr), value in owner.attributes.items() if node == key}),
                    (key, 'references', owner.references[key, ua.ObjectIds.References, ua.BrowseDirection.Both]),
                    (key, 'parents', owner.references[key, ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse]),
                    (key, 'children', refs)])
            # Durable raw records first, then the JSON queue commit. A crash in
            # between repeats the batch; it can never skip an uncaptured node.
            self.metadata_cache.put_bundle(records)
            for key, refs in zip(keys, branches):
                for ref in refs:
                    child = local_id(ref.NodeId)
                    self.node_classes[child] = int(ref.NodeClass)
                    self.hierarchical_types.add(ref.ReferenceTypeId.to_string())
                    if child not in FORBIDDEN and child not in discovered:
                        discovered.add(child)
                        state['discovered'].append(child)
                        state['pending'].append(child)
                        self.parent_ids.setdefault(child, key)
                state['branches'][key] = branch_signature(refs)
                state['processed'].append(key)
                state['pending'].remove(key)
                state['failed'].pop(key, None)
                if self.session_restore is not None:
                    self.session_restore.known.update(discovered)
                    self.session_restore.available.update(discovered)
                    self.session_restore.browsed.add(key)
            state['browse_complete'] = not state['pending']
            self.save()
            LOG.info('Raw nodes saved=%d discovered=%d queued=%d (attributes and references included)',
                     len(state['processed']), len(discovered), len(state['pending']))
        LOG.info('Raw queue complete: all node data is on disk; remaining work is local')

    async def run_capture(self, seed=None):
        if seed:
            raise ValueError('Browse-only/two-pass checkpoints cannot establish complete raw nodes; use a fresh output name without --browse-checkpoint')
        options = self.options()
        options['workflow'] = 'raw-snapshot-v2-one-pass'
        if self.args.reset_resume:
            self.store.reset()
        loaded = None
        if self.store.path.exists():
            if not self.args.resume:
                raise ValueError('Capture checkpoint exists; use --resume')
            loaded = self.store.load()
            if loaded['options'] != options:
                raise ValueError('Capture options/version changed. Old two-pass checkpoints are not reusable; use a fresh output filename.')
        try:
            # A fully captured local cache can be republished without reconnecting.
            if loaded and loaded.get('raw_capture_complete'):
                self.state = loaded
                self.metadata_cache = MetadataCache(self.store.directory / 'metadata.sqlite',
                    {'identity': loaded['identity'], 'options': options})
                publish_snapshot(self.metadata_cache, loaded, self.args.outputFile)
                LOG.info('Raw snapshot published locally: %s', self.args.outputFile)
                return
            identity = await self.identify(await self.connect())
            if identity['root_branch'] == branch_signature([]):
                raise ValueError('BrowseProvider has no children; load the Plant SCADA project before capture')
            if loaded:
                if loaded['identity'] != identity:
                    raise ValueError('Server/root/namespace identity differs from capture checkpoint')
                self.state = loaded
                self.session_restore = SessionBrowseRestore(loaded, self.browse_group, local_id,
                                                            branch_signature, self.args.browse_workers)
                await self.session_restore.replay_all()
                self.client.uaclient = RestoredSession(self.client.uaclient, self.session_restore.aliases)
                self.parent_ids = self.session_restore.aliases.parent_ids
                self.node_classes.update(self.session_restore.node_classes)
                self.hierarchical_types.update(self.session_restore.hierarchical_types)
            else:
                root = identity['root']
                self.state = dict(schema=SCHEMA, version=VERSION, identity=identity, options=options,
                    discovered=[root], processed=[], pending=[root], failed={}, branches={},
                    browse_complete=False, export_ids=[], chunks={}, complete=False)
            self.metadata_cache = MetadataCache(self.store.directory / 'metadata.sqlite',
                {'identity': identity, 'options': options})
            await self.capture_queue()
            ids = sorted(self.state['discovered'])
            manifest = publish_snapshot(self.metadata_cache, self.state, self.args.outputFile)
            self.state['raw_capture_complete'] = True
            LOG.info('Raw capture complete: %s; %d nodes; bad attribute statuses: %s',
                     self.args.outputFile, len(ids), manifest['bad_attribute_counts'])
        except Exception as exc:
            if self.state is not None:
                for key in self.state['pending'][:min(self.args.browse_workers, self.export_workers)]:
                    self.state['failed'][key] = {'error': repr(exc)}
            raise
        finally:
            try:
                self.save()
            finally:
                if self.metadata_cache:
                    self.metadata_cache.close()
                clients = [self.client, getattr(getattr(self, 'guard_exporter', None), 'client', None)]
                for client in clients:
                    if client is not None:
                        try:
                            await asyncio.wait_for(client.disconnect(), 5)
                        except (Exception, asyncio.CancelledError) as exc:
                            LOG.debug('Disconnect cleanup: %s', exc)


async def convert_snapshot(args):
    source = Path(args.snapshot).resolve()
    output = Path(args.output).resolve()
    if source in (output, Path(str(output) + '.audit.json')) or source.is_relative_to(Path(str(output) + '.offline-resume')):
        raise ValueError('XML output must differ from raw snapshot')
    layout = getattr(args, 'layout', 'original')
    if layout in ('optix-folders', 'optix-direct') and args.namespace:
        raise ValueError('Folder layouts require the complete snapshot; omit --namespace')
    cache, manifest = open_snapshot(args.snapshot)
    try:
        ids = [key for key in manifest['ids'] if not args.namespace
               or ua.NodeId.from_string(key).NamespaceIndex in args.namespace]
        if not ids:
            raise ValueError('No nodes match the namespace filter')
        # XML chunks are local/recoverable and keyed to the exact immutable snapshot.
        with ResumeStore(args.output + '.offline-resume') as store:
            options = dict(chunk_size=args.chunk_size, snapshot_sha256=digest(Path(args.snapshot).read_bytes()),
                           namespaces=args.namespace, allow_bad_datatype=args.allow_bad_datatype,
                           layout=layout, layout_version=LAYOUT_VERSION)
            if store.path.exists():
                state = store.load()
                if state['options'] != options:
                    raise ValueError('Offline conversion options/snapshot changed; choose a new output filename')
            else:
                state = dict(schema=SCHEMA, version=VERSION, identity=manifest['identity'], options=options,
                    discovered=ids, processed=ids, pending=[], failed={}, branches={key:'' for key in ids},
                    browse_complete=True, export_ids=ids, chunks={}, complete=False, datatype_exceptions={})
            try:
                for offset in range(0, len(ids), args.chunk_size):
                    group = ids[offset:offset + args.chunk_size]
                    index = offset // args.chunk_size
                    if str(index) in state['chunks']:
                        store.read_chunk(state, index, group)
                        continue
                    owner = ChunkClient(SimpleNamespace(uaclient=OfflineSession()), metadata_cache=cache,
                        allow_bad_datatype=args.allow_bad_datatype, plant_namespace=manifest['identity']['plant_index'])
                    try:
                        nodes = await owner.prepare(group)
                    finally:
                        state['datatype_exceptions'].update(owner.datatype_exceptions)
                    writer = XmlExporter(owner, strict=True, namespace_array=manifest['identity']['namespace_table'])
                    await writer.build_etree(nodes)
                    store.write_chunk(state, index, ET.tostring(writer.etree.getroot(), encoding='utf-8', xml_declaration=True), group)
                    LOG.info('Offline XML: %d/%d nodes', offset + len(group), len(ids))
                audit = dict(raw_snapshot=str(Path(args.snapshot).resolve()),
                    bad_attribute_counts=manifest['bad_attribute_counts'], datatype_exceptions=state['datatype_exceptions'])
                def finalize(data):
                    result, layout_audit = transform(data, layout)
                    audit['layout'] = layout_audit
                    atomic_write(Path(args.output + '.audit.json'), encode(audit))
                    return result
                merge_chunks(store, state, args.output, finalizer=finalize)
                LOG.info('Final XML created offline: %s; %d nodes, %d unvalidated DataType exceptions',
                         args.output, audit['layout'].get('nodes', len(ids)), len(state['datatype_exceptions']))
            finally:
                store.save(state)
    finally:
        cache.close()


def main():
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('asyncua').setLevel(logging.WARNING)
    try:
        if sys.argv[1] == 'capture':
            p = connection_parser()
            p.description = 'Capture raw BrowseProvider metadata; existing certificate required; no XML generation'
            p.add_argument('--browse-checkpoint', help='Import existing browse checkpoint directory into a separate capture checkpoint')
            args = p.parse_args(sys.argv[2:])
            if args.export_values or args.allow_bad_datatype or args.namespaces or args.validate_resume:
                p.error('Capture preserves all structure and raw statuses; use namespace/type policy options during offline xml conversion')
            if bool(args.certificate) != bool(args.private_key) or args.browse_retries < 0:
                p.error('Specify both certificate/key; browse retries must be nonnegative')
            directory = args.resume_dir or args.outputFile + '.capture'
            if args.browse_checkpoint and Path(directory).resolve() == Path(args.browse_checkpoint).resolve():
                p.error('Capture directory must differ from imported checkpoint directory')
            if Path(args.outputFile).resolve().is_relative_to(Path(directory).resolve()):
                p.error('Raw output must be outside capture checkpoint directory')
            with ResumeStore(directory) as store:
                asyncio.run(RawCapture(args, store).run_capture(args.browse_checkpoint))
        else:
            p = argparse.ArgumentParser(description='Create Optix XML from a raw snapshot with zero OPC UA requests')
            p.add_argument('snapshot')
            p.add_argument('output')
            p.add_argument('--namespace', type=int, action='append')
            p.add_argument('--chunk-size', type=positive, default=200)
            p.add_argument('--allow-bad-datatype', action='store_true')
            p.add_argument('--layout', choices=LAYOUTS, default='original',
                           help='original keeps the captured model; optix-folders groups tags; optix-direct puts tag parameters in their containing folders')
            asyncio.run(convert_snapshot(p.parse_args(sys.argv[2:])))
        return 0
    except KeyboardInterrupt:
        LOG.warning('Interrupted; committed raw data/XML chunks retained')
        return 130
    except Exception as exc:
        LOG.error('Stopped (%s): %s; committed work retained', type(exc).__name__, exc)
        return 1
