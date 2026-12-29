#!/usr/bin/env python3
"""Resumable, secure BrowseProvider exporter for AVEVA Plant SCADA."""
import argparse
import asyncio
import datetime as dt
import logging
import socket
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from asyncua import Client, ua, __version__ as asyncua_version
from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from MetadataCache import MetadataCache
from ResumeState import ResumeStore, SCHEMA, VERSION, digest, encode, merge_chunks
from UaExportServices import FORBIDDEN, ChunkClient, ReadBatchPolicy, browse_many, local_id
from XmlExporterOptix import XmlExporter
from SessionBrowseRestore import SessionBrowseRestore, RestoredSession

LOG = logging.getLogger('plantscada_export')
PLANT_URI = 'PlantSCADA.OPCUA.Browse'



def namespace_index(table):
    if table.count(PLANT_URI) != 1:
        raise ValueError(f'Expected one namespace URI exactly {PLANT_URI!r}; found {table.count(PLANT_URI)}')
    return table.index(PLANT_URI)


def branch_signature(refs):
    rows = sorted((local_id(r.NodeId), r.ReferenceTypeId.to_string(), r.BrowseName.to_string(),
                   int(r.NodeClass), r.IsForward) for r in refs)
    return digest(encode(rows))


class NodeXMLExporter:
    def __init__(self, args, store):
        self.client = None
        self.logger = LOG
        self.args = args
        self.store = store
        self.state = None
        self.selected_cert = None
        self.session_restore = None
        self.parent_ids = {}
        self.node_classes = {}
        self.hierarchical_types = set()
        self.metadata_cache = None
        self.export_workers = args.export_workers or min(args.browse_workers, 12)
        self.read_policy = ReadBatchPolicy(args.read_batch_size)

    @staticmethod
    def _default_certificate_paths(cert_dir):
        cert_dir = Path(cert_dir).resolve()
        return (
            cert_dir / "NodeXmlExporterOptix.der",
            cert_dir / "NodeXmlExporterOptix.pem",
        )

    @staticmethod
    def _create_client_certificate(cert_path, key_path, application_uri):
        """
        Create a persistent OPC UA application-instance certificate and private key.

        The same certificate/key pair is reused on later runs so Plant SCADA only
        needs to trust the exporter once.
        """
        cert_path = Path(cert_path)
        key_path = Path(key_path)

        if cert_path.exists() and key_path.exists():
            return False

        cert_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.parent.mkdir(parents=True, exist_ok=True)

        hostname = socket.gethostname()

        private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )

        subject = issuer = x509.Name(
            [
                x509.NameAttribute(
                    NameOID.COMMON_NAME,
                    f"NodeXmlExporterOptix@{hostname}",
                ),
                x509.NameAttribute(
                    NameOID.ORGANIZATION_NAME,
                    "NodeXmlExporterOptix",
                ),
            ]
        )

        now = dt.datetime.now(dt.timezone.utc)

        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.UniformResourceIdentifier(application_uri),
                        x509.DNSName(hostname),
                    ]
                ),
                critical=False,
            )
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=True,
                    key_encipherment=True,
                    data_encipherment=True,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
            )
            .sign(private_key, hashes.SHA256())
        )

        key_path.write_bytes(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )

        cert_path.write_bytes(
            certificate.public_bytes(serialization.Encoding.DER)
        )

        return True

    async def _configure_security(self, cert_dir):
        endpoints = await self.client.connect_and_get_server_endpoints()

        policy_uri = SecurityPolicyBasic256Sha256.URI
        secure_endpoint = next(
            (
                endpoint
                for endpoint in endpoints
                if endpoint.SecurityPolicyUri == policy_uri
                and endpoint.SecurityMode == ua.MessageSecurityMode.SignAndEncrypt
            ),
            None,
        )

        if secure_endpoint is None:
            available = sorted({f"{ep.SecurityPolicyUri} / {ep.SecurityMode}" for ep in endpoints})
            raise RuntimeError(
                "Plant SCADA did not advertise a Basic256Sha256 / SignAndEncrypt endpoint.\n"
                "Advertised endpoints:\n  " + "\n  ".join(available)
            )

        hostname = socket.gethostname()
        application_uri = f"urn:{hostname}:NodeXmlExporterOptix"
        self.client.application_uri = application_uri
        self.client.name = "NodeXmlExporterOptix"
        self.client.description = "NodeXmlExporterOptix"

        cert_path, key_path = self._certificate_paths(cert_dir)

        created = self._create_client_certificate(
            cert_path,
            key_path,
            application_uri,
        )

        if created:
            self.logger.warning("Created OPC UA client certificate:")
            self.logger.warning("  Certificate: %s", cert_path)
            self.logger.warning("  Private key:  %s", key_path)
            self.logger.warning(
                "Plant SCADA may reject the first secure connection until "
                "this certificate is trusted."
            )

        self.logger.info(
            "Using OPC UA security: Basic256Sha256 / SignAndEncrypt"
        )

        # server_certificate is intentionally omitted.
        # asyncua discovers the server certificate from GetEndpoints.
        await self.client.set_security(
            SecurityPolicyBasic256Sha256,
            certificate=str(cert_path),
            private_key=str(key_path),
            mode=ua.MessageSecurityMode.SignAndEncrypt,
        )

    def _certificate_paths(self, cert_dir):
        if self.selected_cert:
            return self.selected_cert
        return self._default_certificate_paths(cert_dir)

    async def connect(self):
        args = self.args
        self.client = Client(args.serverUrl, timeout=args.request_timeout)
        self.client.session_timeout = 600_000
        if args.username:
            self.client.set_user(args.username)
        if args.password:
            self.client.set_password(args.password)
        if args.certificate:
            self.selected_cert = (Path(args.certificate).resolve(), Path(args.private_key).resolve())
            if not all(p.is_file() for p in self.selected_cert):
                raise ValueError('Explicit certificate and private key must both exist')
        else:
            standard = self._default_certificate_paths(args.cert_dir)
            common = (Path('rcc_ftoptix_common_client.der').resolve(),
                      Path('rcc_ftoptix_common_client.pem').resolve())
            self.selected_cert = standard
            if args.cert_dir == 'certs' and not any(p.exists() for p in standard) and any(p.exists() for p in common):
                self.selected_cert = common
        cert, key = self.selected_cert
        if cert.exists() != key.exists():
            raise ValueError('Only one certificate/key file exists; refusing to replace a trusted identity')
        if cert.exists():
            self.validate_certificate(cert, key)
        await self._configure_security(args.cert_dir)
        certificate = self.validate_certificate(cert, key)
        self.client.application_uri = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(x509.UniformResourceIdentifier)[0]
        LOG.info('Persistent certificate: %s', cert)
        await self.client.connect()
        LOG.info('Client connected to %s (Basic256Sha256 / SignAndEncrypt)', args.serverUrl)
        return digest(cert.read_bytes())

    @staticmethod
    def validate_certificate(cert, key):
        certificate = x509.load_der_x509_certificate(cert.read_bytes())
        private_key = serialization.load_pem_private_key(key.read_bytes(), password=None)
        if certificate.public_key().public_numbers() != private_key.public_key().public_numbers():
            raise ValueError('Certificate and private key do not match')
        uris = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
            x509.UniformResourceIdentifier)
        if not uris:
            raise ValueError('Certificate has no application URI')
        return certificate

    async def identify(self, cert_hash):
        table = await self.client.get_namespace_array()
        plant_ns = namespace_index(table)
        if len(table) != len(set(table)):
            raise ValueError('Duplicate namespace URIs prevent safe export')
        LOG.info('Namespace table: %s', '; '.join(f'NS{i}={uri}' for i, uri in enumerate(table)))
        if self.args.namespaces and any(i < 0 or i >= len(table) for i in self.args.namespaces):
            raise ValueError('Explicit namespace index is outside the namespace table')
        refs = (await browse_many(self.client.uaclient, [ua.NodeId(ua.ObjectIds.ObjectsFolder)]))[0]
        candidates = [r for r in refs if r.BrowseName.Name == 'BrowseProvider']
        preferred = [r for r in candidates if r.NodeId.NamespaceIndex == plant_ns]
        candidates = preferred or candidates
        if len(candidates) != 1:
            raise ValueError('Could not identify a unique Objects/BrowseProvider')
        root = local_id(candidates[0].NodeId)
        self.node_classes[root] = int(candidates[0].NodeClass)
        self.hierarchical_types.add(candidates[0].ReferenceTypeId.to_string())
        self.parent_ids[root] = ua.NodeId(ua.ObjectIds.ObjectsFolder).to_string()
        if root in FORBIDDEN:
            raise ValueError('BrowseProvider resolves to a forbidden standard root')
        children = (await browse_many(self.client.uaclient, [ua.NodeId.from_string(root)]))[0]
        server_array = await self.client.get_node(ua.ObjectIds.Server_ServerArray).read_value()
        build_info = await self.client.get_node(ua.ObjectIds.Server_ServerStatus_BuildInfo).read_value()
        LOG.info('BrowseProvider found: %s; Plant SCADA namespace detected: %d', root, plant_ns)
        return dict(namespace_table=table, plant_uri=PLANT_URI, plant_index=plant_ns, root=root,
                    root_name=candidates[0].BrowseName.to_string(), root_branch=branch_signature(children),
                    server_array=server_array, build_info=str(build_info), certificate_sha256=cert_hash,
                    server_certificate_sha256=digest(self.client.security_policy.peer_certificate))

    def options(self):
        args = self.args
        return dict(endpoint=args.serverUrl, output=str(Path(args.outputFile).resolve()),
                    namespaces=sorted(set(args.namespaces)) if args.namespaces else None,
                    chunk_size=args.export_chunk_size, values=args.export_values,
                    username=args.username, project_revision=args.project_revision,
                    asyncua_version=asyncua_version,
                    security='Basic256Sha256/SignAndEncrypt', start='browseprovider')

    def save(self):
        if self.state is not None:
            self.store.save(self.state)
            LOG.info('Checkpoint saved: processed=%d discovered=%d queued=%d chunks=%d',
                     len(self.state['processed']), len(self.state['discovered']),
                     len(self.state['pending']), len(self.state['chunks']))

    async def browse_group(self, group):
        for attempt in range(self.args.browse_retries + 1):
            try:
                return await asyncio.wait_for(browse_many(self.client.uaclient,
                    [ua.NodeId.from_string(key) for key in group]), self.args.browse_timeout)
            except Exception as exc:
                if attempt == self.args.browse_retries:
                    raise
                LOG.warning('Browse retry %d for %s: %s', attempt + 1, group[0], exc)
                await asyncio.sleep(min(attempt + 1, 3))

    async def browse(self):
        state = self.state
        discovered = set(state['discovered'])
        processed = set(state['processed'])
        saved_at = len(processed)
        while state['pending']:
            width = self.args.browse_batch_size
            keys = state['pending'][:self.args.browse_workers * width]
            groups = [keys[i:i + width] for i in range(0, len(keys), width)]
            if self.session_restore is not None:
                await self.session_restore.ensure(keys)
            results = await asyncio.gather(*(self.browse_group(group) for group in groups), return_exceptions=True)
            errors = []
            # One coordinator mutates state, in deterministic request order, without awaits.
            for group, result in zip(groups, results):
                if isinstance(result, BaseException):
                    for key in group:
                        state['failed'][key] = dict(error=repr(result),
                            attempts=state['failed'].get(key, {}).get('attempts', 0) + self.args.browse_retries + 1)
                    errors.append(result)
                    continue
                for key, refs in zip(group, result):
                    fingerprint = branch_signature(refs)
                    for ref in refs:
                        self.node_classes[local_id(ref.NodeId)] = int(ref.NodeClass)
                        self.hierarchical_types.add(ref.ReferenceTypeId.to_string())
                    children = sorted({local_id(ref.NodeId) for ref in refs} - FORBIDDEN)
                    for child in children:
                        if child not in discovered:
                            discovered.add(child)
                            state['discovered'].append(child)
                            state['pending'].append(child)
                            self.parent_ids.setdefault(child, key)
                    state['branches'][key] = fingerprint
                    if self.session_restore is not None:
                        self.session_restore.known.update(children)
                        self.session_restore.available.update(children)
                        self.session_restore.browsed.add(key)
                    processed.add(key)
                    state['processed'].append(key)
                    state['pending'].remove(key)
                    state['failed'].pop(key, None)
                    state['browse_complete'] = not state['pending']
                    if len(processed) - saved_at >= self.args.checkpoint_every:
                        self.save()
                        saved_at = len(processed)
            if errors:
                raise RuntimeError(f'Browse stopped; failed branches remain pending: {errors[0]!r}') from errors[0]
        state['browse_complete'] = True
        LOG.info('Browse complete: %d nodes; no pending branches', len(discovered))
        self.save()

    async def validate_branches(self):
        LOG.info('Full resume validation: checking %d completed branches', len(self.state['processed']))
        keys = self.state['processed']
        for offset in range(0, len(keys), self.args.browse_workers * self.args.browse_batch_size):
            group = keys[offset:offset + self.args.browse_workers * self.args.browse_batch_size]
            width = self.args.browse_batch_size
            groups = [group[i:i + width] for i in range(0, len(group), width)]
            if self.session_restore is not None:
                await self.session_restore.ensure(group)
            results = await asyncio.gather(*(self.browse_group(g) for g in groups))
            for ids, refs in zip(groups, results):
                for key, children in zip(ids, refs):
                    if branch_signature(children) != self.state['branches'][key]:
                        raise ValueError(f'Address space changed under {key}; use --reset-resume')
            if offset % 500 == 0:
                LOG.info('Resume validation checked %d branches', min(offset + len(group), len(keys)))

    async def export_chunks(self):
        state = self.state
        if not state['export_ids']:
            filters = self.args.namespaces
            # Automatic namespace detection identifies Plant SCADA, but we retain all
            # descendants, including any cross-namespace properties/extensions.
            state['export_ids'] = sorted(key for key in state['discovered']
                if not filters or ua.NodeId.from_string(key).NamespaceIndex in filters)
            if not state['export_ids']:
                raise ValueError('No nodes match the namespace filter')
            self.save()
        size = self.args.export_chunk_size
        count = (len(state['export_ids']) + size - 1) // size
        for index in range(count):
            ids = state['export_ids'][index * size:(index + 1) * size]
            if str(index) in state['chunks']:
                self.store.read_chunk(state, index, ids)
                LOG.info('Export chunk %d/%d already complete; skipped', index + 1, count)
                continue
            LOG.info('Export chunk %d/%d: %d nodes', index + 1, count, len(ids))
            if self.session_restore is not None:
                await self.session_restore.ensure(ids)
            cached = ChunkClient(self.client, parent_ids=self.parent_ids, read_policy=self.read_policy,
                node_classes=self.node_classes, metadata_cache=self.metadata_cache,
                workers=self.export_workers, hierarchical_types=self.hierarchical_types,
                allow_bad_datatype=self.args.allow_bad_datatype, plant_namespace=state['identity'].get('plant_index'))
            try:
                nodes = await cached.prepare(ids, self.args.read_batch_size, self.args.browse_batch_size)
            finally:
                state.setdefault('datatype_exceptions', {}).update(cached.datatype_exceptions)
                if cached.datatype_exceptions:
                    LOG.warning('Chunk uses %d server DataType payloads with BAD status; recorded in checkpoint datatype_exceptions',
                                len(cached.datatype_exceptions))
            def progress(done):
                if (done + 1) % 50 == 0:
                    LOG.info('Chunk XML built: %d/%d nodes', done + 1, len(ids))
            writer = XmlExporter(cached, self.args.export_values, progress, strict=True,
                                 namespace_array=state['identity']['namespace_table'])
            await writer.build_etree(nodes)
            data = ET.tostring(writer.etree.getroot(), encoding='utf-8', xml_declaration=True)
            self.store.write_chunk(state, index, data, ids)
            LOG.info('Export chunk %d/%d committed', index + 1, count)

    def validate_datatype_policy(self, state):
        requested = bool(self.args.allow_bad_datatype)
        if state.get('allow_bad_datatype', False) != requested and (
                state['chunks'] or state.get('datatype_exceptions')):
            raise ValueError('DataType compatibility policy changed after XML work; keep the same flag or reset')
        state['allow_bad_datatype'] = requested
        if requested:
            LOG.warning('DataType compatibility enabled: bad-status server type payloads may be used. '
                        'These types are NOT validated; review checkpoint datatype_exceptions before Optix use.')

    async def run(self):
        options = self.options()
        output = Path(self.args.outputFile).resolve()
        if output.parent == self.store.directory and (
            output.name in ('checkpoint.json', 'export.lock') or output.name.startswith('chunk-')
        ):
            raise ValueError('Output path conflicts with reserved resume-state files')
        loaded = None
        if self.args.reset_resume:
            self.store.reset()
            LOG.info('Previous checkpoint/chunks reset')
        if self.store.path.exists():
            if not self.args.resume:
                raise ValueError('Checkpoint exists. Use --resume or --reset-resume')
            loaded = self.store.load()
            if loaded['options'] != options:
                changed = [k for k in options if loaded['options'].get(k) != options[k]]
                raise ValueError(f'Resume options changed: {changed}; use --reset-resume')
            self.validate_datatype_policy(loaded)
            size = options['chunk_size']
            count = (len(loaded['export_ids']) + size - 1) // size
            if count and len(loaded['chunks']) == count and not self.args.validate_resume:
                # Completed chunks are immutable: recovery/final merge needs no server.
                merge_chunks(self.store, loaded, self.args.outputFile)
                LOG.info('Final XML created locally: %s (complete)', self.args.outputFile)
                return
        elif self.args.resume:
            LOG.info('No checkpoint found; starting a fresh export')
        try:
            cert_hash = await self.connect()
            identity = await self.identify(cert_hash)
            if loaded:
                if loaded['identity'] != identity:
                    changed = [k for k in identity if loaded['identity'].get(k) != identity[k]]
                    raise ValueError(f'Server/root/namespace identity changed: {changed}; use --reset-resume')
                self.state = loaded
                self.session_restore = SessionBrowseRestore(
                    self.state, self.browse_group, local_id, branch_signature, self.args.browse_workers)
                LOG.info('Resume loaded: processed=%d pending=%d completed chunks=%d',
                         len(loaded['processed']), len(loaded['pending']), len(loaded['chunks']))
                # All allocating parents must be replayed before XML reference
                # reads or pending browses can allocate additional session IDs.
                await self.session_restore.replay_all()
                self.client.uaclient = RestoredSession(self.client.uaclient, self.session_restore.aliases)
                self.parent_ids = self.session_restore.aliases.parent_ids
                self.node_classes.update(self.session_restore.node_classes)
                self.hierarchical_types.update(self.session_restore.hierarchical_types)
                if self.args.validate_resume:
                    await self.validate_branches()
            else:
                root = identity['root']
                self.state = dict(schema=SCHEMA, version=VERSION, identity=identity, options=options,
                    discovered=[root], processed=[], pending=[root], failed={}, branches={},
                    browse_complete=False, export_ids=[], chunks={}, complete=False)
                self.save()
            self.validate_datatype_policy(self.state)
            self.metadata_cache = MetadataCache(self.store.directory / 'metadata.sqlite',
                {'identity': self.state['identity'], 'options': self.state['options']})
            await self.browse()
            await self.export_chunks()
            merge_chunks(self.store, self.state, self.args.outputFile)
            LOG.info('Final XML created: %s (complete, %d nodes)', self.args.outputFile, len(self.state['export_ids']))
        finally:
            # No worker mutates state here; gather cancels its children on Ctrl+C.
            try:
                self.save()
            finally:
                if self.metadata_cache is not None:
                    self.metadata_cache.close()
                if self.client is not None:
                    try:
                        await asyncio.wait_for(self.client.disconnect(), timeout=5)
                    except (Exception, asyncio.CancelledError) as exc:
                        LOG.debug('Session cleanup after stop: %s', exc)


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def positive_float(value):
    number = float(value)
    if not 0 < number < float('inf'):
        raise argparse.ArgumentTypeError('must be finite and positive')
    return number


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('serverUrl')
    p.add_argument('outputFile')
    p.add_argument('-n', '--namespace', dest='namespaces', action='append', type=int,
                   help='Explicit export namespace filter; default preserves every BrowseProvider descendant')
    p.add_argument('-u', '--username', default='')
    p.add_argument('-p', '--password', default='')
    p.add_argument('-v', '--values', dest='export_values', action='store_true')
    p.add_argument('--security', choices=('auto', 'basic256sha256'), default='basic256sha256',
                   help='Both choices require Basic256Sha256 / SignAndEncrypt')
    p.add_argument('--cert-dir', default='certs')
    p.add_argument('--certificate', help='Existing DER certificate (requires --private-key)')
    p.add_argument('--private-key', help='Matching existing PEM key')
    p.add_argument('--start', choices=('browseprovider',), default='browseprovider')
    p.add_argument('--browse-workers', type=positive, default=12)
    p.add_argument('--browse-timeout', type=positive_float, default=20)
    p.add_argument('--browse-retries', type=int, default=1)
    p.add_argument('--request-timeout', type=positive_float, default=30)
    p.add_argument('--checkpoint-every', type=positive, default=50)
    p.add_argument('--export-chunk-size', type=positive, default=200)
    p.add_argument('--allow-bad-datatype', action='store_true',
                   help='Explicit Plant SCADA compatibility: use concrete built-in DataType payloads with Bad/BadDeviceFailure; audit in checkpoint; types are not validated')
    p.add_argument('--export-workers', type=positive,
                   help='Concurrent XML metadata/reference requests; default browse-workers capped at 12')
    p.add_argument('--browse-batch-size', type=positive, default=1,
                   help='Nodes per Browse request; conservative default 1; try 8 only after benchmarking')
    p.add_argument('--read-batch-size', type=positive, default=16,
                   help='Maximum attributes per Read request (default 16; reduced automatically after a responsive-server timeout)')
    modes = p.add_mutually_exclusive_group()
    modes.add_argument('--resume', action='store_true')
    modes.add_argument('--reset-resume', action='store_true')
    p.add_argument('--resume-dir')
    p.add_argument('--project-revision', default='', help='Operator project/configuration revision; must match on resume')
    p.add_argument('--validate-resume', action='store_true',
                   help='Recheck every completed branch fingerprint; adds Browse requests')
    return p


def main():
    p = parser()
    args = p.parse_args()
    if bool(args.certificate) != bool(args.private_key):
        p.error('--certificate and --private-key must be specified together')
    if args.allow_bad_datatype and args.export_values:
        p.error('--allow-bad-datatype supports structure-only export; omit --values')
    if args.browse_retries < 0:
        p.error('--browse-retries must be nonnegative')
    if args.validate_resume and not args.resume:
        p.error('--validate-resume requires --resume')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('asyncua').setLevel(logging.WARNING)
    directory = args.resume_dir or args.outputFile + '.resume'
    try:
        with ResumeStore(directory) as store:
            asyncio.run(NodeXMLExporter(args, store).run())
        return 0
    except KeyboardInterrupt:
        LOG.warning('Interrupted; checkpoint saved where initialized. Restart with --resume. No incomplete XML published.')
        return 130
    except Exception as exc:
        LOG.error('Export stopped (%s): %s. Completed work is retained; fix the issue/restart Plant SCADA and use --resume.',
                  type(exc).__name__, str(exc) or repr(exc))
        return 1


if __name__ == '__main__':
    sys.exit(main())
