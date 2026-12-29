"""Desktop OPC UA browser for exporting a selected Plant SCADA object or variable."""
import argparse
import asyncio
from collections import deque
from concurrent.futures import CancelledError
import logging
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import threading
from time import monotonic
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from types import SimpleNamespace
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from asyncua import Client, ua

from FieldYamlExporter import find_browse_provider, read_types, yaml_fragment
from GuiCheckpoint import (GuiCheckpoint, GuiResumeSession, MissingCheckpointData, OfflineCheckpointSession,
                           checkpoint_path, decode_paths, encode_paths)
from NodeXmlExporterOptix_PlantSCADA import FORBIDDEN, NodeXMLExporter, local_id, namespace_index
from OptixLayout import HIERARCHICAL, ID_ATTRIBUTES, PLANT_URI, UA_URI, direct_parameters, parse_id, pretty_xml
from ResumeState import Q, atomic_write, digest
from UaExportServices import ChunkClient, ReadBatchPolicy, browse_many
from XmlExporterOptix import XmlExporter

OBJECTS = ua.NodeId(ua.ObjectIds.ObjectsFolder).to_string()
CONTAINERS = (ua.NodeClass.Object, ua.NodeClass.View)
XML_PROFILES = (PLANT_URI, 'KEPServerEnterprise')
SECURE = 'Basic256Sha256 / Sign & Encrypt'
ANONYMOUS = 'None / Anonymous'
AVEVA_REJECTED_CERTS = Path(r'C:\ProgramData\AVEVA\PCS\OPC UA Rejected Client Certificates\certs')
LOG = logging.getLogger('plantscada_export')


def duration(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}h {minutes:02d}m' if hours else f'{minutes}m {seconds:02d}s'


def label(ref):
    return ref.DisplayName.Text or ref.BrowseName.Name or local_id(ref.NodeId)


def saved_endpoint(url):
    endpoint = urlsplit(url)
    return endpoint._replace(netloc=endpoint.netloc.rsplit('@', 1)[-1]).geturl()


def trim_xml(root, selected, parents):
    """Keep selected nodes, their internal references and namespace-zero dependencies."""
    ids = {node.get('NodeId') for node in root if node.get('NodeId')}
    for node in root:
        node_id = node.get('NodeId')
        if node_id is None:
            continue
        refs = node.find(Q + 'References')
        if refs is None:
            refs = ET.SubElement(node, Q + 'References')
        for ref in list(refs):
            target = ref.text or ''
            if target not in ids and target.startswith('ns=') and not target.startswith('ns=0;'):
                refs.remove(ref)
        if node_id in selected and node.tag in {Q + 'UAObject', Q + 'UAVariable', Q + 'UAMethod'}:
            node.set('ParentNodeId', OBJECTS)
            if not any(ref.text == OBJECTS and ref.get('IsForward') == 'false' for ref in refs):
                ET.SubElement(refs, Q + 'Reference', ReferenceType='i=35', IsForward='false').text = OBJECTS
        elif node.get('ParentNodeId') and node.get('ParentNodeId') not in ids:
            if parents[node_id] in ids:
                node.set('ParentNodeId', parents[node_id])
            else:
                node.attrib.pop('ParentNodeId')


def apply_xml_profile(root, profile, source_namespace):
    if profile not in XML_PROFILES:
        raise ValueError(f'Unknown XML namespace profile: {profile}')
    table = root.find(Q + 'NamespaceUris')
    models = root.find(Q + 'Models')
    if not 0 < source_namespace <= len(table):
        raise ValueError(f'Invalid source namespace for selected XML node: {source_namespace}')

    aliases = root.find(Q + 'Aliases')
    used_aliases = set()

    def remap(value):
        if not value.startswith(('ns=', 'i=', 's=', 'g=', 'b=')):
            used_aliases.add(value)
            return value
        _, index, identifier = parse_id(value)
        if index == 0:
            return identifier
        if index == source_namespace:
            return 'ns=1;' + identifier
        raise ValueError(f'Cannot export a single XML namespace. The selection depends on {value}.')

    for element in root.iter():
        for attribute in ID_ATTRIBUTES & element.attrib.keys():
            element.set(attribute, remap(element.get(attribute)))
        if element.tag == Q + 'Reference':
            element.text = remap(element.text)
        name = element.get('BrowseName')
        if name is not None:
            index, separator, local_name = name.partition(':')
            if separator and index.isdecimal():
                if int(index) not in (0, source_namespace):
                    raise ValueError(f'Cannot export BrowseName from another namespace: {name}')
                element.set('BrowseName', f'{int(int(index) != 0)}:{local_name}')

    if aliases is not None:
        for alias in list(aliases):
            if alias.get('Alias') in used_aliases:
                alias.text = remap(alias.text)
            else:
                aliases.remove(alias)
    table.clear()
    ET.SubElement(table, Q + 'Uri').text = profile
    models.clear()
    model = ET.SubElement(models, Q + 'Model', ModelUri=profile)
    ET.SubElement(model, Q + 'RequiredModel', ModelUri=UA_URI)


def format_direct_selection(root, selected, strip_project_prefix=True):
    """Apply the proven Optix direct layout to an already isolated selection."""
    nodes = {node.get('NodeId'): node for node in root if node.get('NodeId')}
    names = [nodes[key].get('BrowseName', '').split(':', 1)[-1] for key in selected]
    prefixes = {name.lstrip('#').partition('.')[0] if '.' in name else '' for name in names}
    prefix = next(iter(prefixes)) if strip_project_prefix and len(prefixes) == 1 else ''
    aliases_el = root.find(Q + 'Aliases')
    aliases = {item.get('Alias'): item.text for item in aliases_el}
    for alias, node_id in (('Organizes', 'i=35'), ('HasComponent', 'i=47'), ('HasTypeDefinition', 'i=40')):
        if alias in aliases and aliases[alias] != node_id:
            raise ValueError(f'Conflicting reference alias: {alias}')
        if alias not in aliases:
            ET.SubElement(aliases_el, Q + 'Alias', Alias=alias).text = node_id
    for key, node in nodes.items():
        refs = node.find(Q + 'References')
        if refs is None:
            refs = ET.SubElement(node, Q + 'References')
        for ref in list(refs):
            kind = ref.get('ReferenceType')
            kind = aliases.get(kind, kind)
            if kind == 'i=40' and node.tag == Q + 'UAObject':
                refs.remove(ref)
            elif kind in HIERARCHICAL:
                if ref.get('IsForward', 'true').lower() in ('false', '0'):
                    refs.remove(ref)
                elif ref.text in nodes:
                    ref.set('ReferenceType', 'Organizes' if nodes[ref.text].tag == Q + 'UAObject' else 'HasComponent')
        node.attrib.pop('ParentNodeId', None)
        if node.tag == Q + 'UAObject':
            ET.SubElement(refs, Q + 'Reference', ReferenceType='HasTypeDefinition').text = 'i=61'
    return direct_parameters(root, prefix)


def seed_hierarchy(owner, nodes, parents, children):
    """Build the references needed by a selected NodeSet from the initial forward Browse."""
    inverse = {key: [] for key in nodes}
    forward = {key: [] for key in nodes}
    for key in nodes:
        for child in children.get(key, ()):
            target = local_id(child.NodeId)
            if target not in nodes:
                continue
            forward[key].append(child)
            ref = ua.ReferenceDescription()
            ref.NodeId = nodes[key].NodeId
            ref.ReferenceTypeId = child.ReferenceTypeId
            ref.IsForward = False
            inverse[target].append(ref)
    for key, node in nodes.items():
        parent_refs = inverse[key]
        parent_refs.sort(key=lambda ref: local_id(ref.NodeId) != parents[key])
        refs = forward[key] + parent_refs
        if not node.TypeDefinition.is_null():
            ref = ua.ReferenceDescription()
            ref.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasTypeDefinition)
            ref.NodeId = node.TypeDefinition
            ref.IsForward = True
            refs.append(ref)
        owner.references[key, ua.ObjectIds.References, ua.BrowseDirection.Both] = refs
        owner.references[key, ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse] = parent_refs


class BrowserSession:
    def __init__(self):
        self.exporter = None
        self.root = None
        self.cache = {}

    async def connect(self, args):
        await self.close()
        try:
            if args.security_mode == ANONYMOUS:
                endpoint = urlsplit(args.serverUrl)
                if args.username or args.password or endpoint.username is not None:
                    raise ValueError('Clear the username and password to connect with None / Anonymous.')
                client = Client(args.serverUrl, timeout=args.request_timeout)
                self.exporter = SimpleNamespace(client=client, args=args,
                                               read_policy=ReadBatchPolicy(args.read_batch_size))
                await client.connect()
            else:
                self.exporter = NodeXMLExporter(args, None)
                await self.exporter.connect()
            self.namespaces = await self.exporter.client.get_namespace_array()
            self.session = self.exporter.client.uaclient
            if PLANT_URI in self.namespaces:
                self.plant_ns = namespace_index(self.namespaces)
                self.root = await find_browse_provider(self.session, self.plant_ns)
                return self.root
            self.plant_ns = None
            root = ua.ReferenceDescription()
            root.NodeId = ua.NodeId(ua.ObjectIds.ObjectsFolder)
            root.NodeClass = ua.NodeClass.Object
            root.BrowseName = ua.QualifiedName('Objects')
            root.DisplayName = ua.LocalizedText('Objects')
            self.root = root
            return root
        except BaseException:
            try:
                await self.close()
            except Exception as exc:
                LOG.debug('Connection cleanup: %s', exc)
            raise

    async def close(self):
        exporter, self.exporter = self.exporter, None
        self.root = None
        self.cache.clear()
        if exporter is not None and exporter.client is not None:
            await exporter.client.disconnect()

    def identity(self):
        certificate = getattr(self.exporter.client.security_policy, 'peer_certificate', None)
        return dict(namespaces=self.namespaces, plant_ns=self.plant_ns,
                    server_certificate=digest(certificate) if certificate else None, username=self.exporter.args.username)

    async def children(self, ref):
        key = local_id(ref.NodeId)
        if key not in self.cache:
            found = (await browse_many(self.session, [ref.NodeId]))[0]
            self.cache[key] = sorted(
                (child for child in found if local_id(child.NodeId) not in FORBIDDEN
                 and (key != OBJECTS or child.NodeId.NamespaceIndex != 0)),
                key=lambda child: label(child).casefold())
        return self.cache[key]

    async def collect(self, selections, progress, checkpoint=None, capture=None):
        pending = deque(selections)
        nodes, parents = {}, {}
        batch = {}
        reused = 0
        while pending:
            ref, parent = pending.popleft()
            key = local_id(ref.NodeId)
            if key in nodes:
                continue
            nodes[key], parents[key] = ref, parent
            if isinstance(self.session, GuiResumeSession):
                self.session.register(ref, parent)
            if len(nodes) == 1 or len(nodes) % 25 == 0:
                progress(f'Discovered {len(nodes)} nodes ({reused} saved branches reused)…')
            if ref.NodeClass in CONTAINERS:
                children = checkpoint.cache.get(key, 'children') if checkpoint else None
                if children is None:
                    children = await self.children(ref)
                    if checkpoint:
                        checkpoint.cache.put_many('children', [(key, children)])
                else:
                    self.cache[key] = children
                    reused += 1
                pending.extend((child, key) for child in children)
            if capture and not self.is_browse_wrapper(ref):
                batch[key] = ref
                if len(batch) >= 64:
                    await capture(batch, parents)
                    batch.clear()
        if batch:
            await capture(batch, parents)
        return nodes, parents

    @staticmethod
    def is_browse_wrapper(ref):
        return ref.NodeId.NamespaceIndex == 0 and (
            local_id(ref.NodeId) == OBJECTS or ref.BrowseName.Name == 'BrowseProvider')

    @staticmethod
    def selections(paths):
        return [(path[-1], local_id(path[-2].NodeId) if len(path) > 1 else OBJECTS) for path in paths]

    async def start_export(self, paths, options, progress):
        output = str(Path(options['path']).resolve())
        options = {**options, 'path': output}
        endpoint = saved_endpoint(self.exporter.args.serverUrl)
        header = dict(endpoint=endpoint, identity=self.identity(), security_mode=self.exporter.args.security_mode,
                      paths=encode_paths(paths), options=options)
        with GuiCheckpoint(checkpoint_path(output), header) as checkpoint:
            await self.capture_during_discovery(paths, checkpoint, options, progress)
            return await self.export_from_checkpoint(checkpoint, paths, self.exporter.args, progress)

    def xml_owner(self, nodes, parents, cache):
        return ChunkClient(self.exporter.client, parent_ids=parents, read_policy=self.exporter.read_policy,
                           node_classes={key: ref.NodeClass for key, ref in nodes.items()},
                           workers=2, plant_namespace=self.plant_ns, metadata_cache=cache,
                           allow_bad_datatype=self.exporter.args.allow_bad_datatype)

    async def capture_during_discovery(self, paths, checkpoint, options, progress):
        captured = 0

        async def capture(nodes, parents):
            nonlocal captured
            progress(f'Discovery · Capturing metadata for {len(nodes):,} nodes ({captured:,} already captured)…')
            nodes = {key: ref for key, ref in nodes.items() if key not in checkpoint.excluded()}

            async def read_batch(batch):
                if options['fmt'] == 'yaml':
                    variables = [ref.NodeId for ref in batch.values() if ref.NodeClass == ua.NodeClass.Variable]
                    if variables:
                        await read_types(self.exporter, variables, self.plant_ns, cache=checkpoint.cache)
                else:
                    owner = self.xml_owner(batch, parents, checkpoint.cache)
                    await owner.prepare(list(batch), read_batch_size=self.exporter.args.read_batch_size,
                                        attributes_only=not options.get('full_references', False))

            def variable_metadata_error(exc):
                return (isinstance(exc, RuntimeError) and str(exc).startswith('XML metadata Read failed:')
                        or options['fmt'] == 'yaml' and isinstance(exc, ValueError)
                        and any(marker in str(exc) for marker in (' DataType:', ' ValueRank:', 'Unsupported DataType', 'Expected scalar ValueRank')))

            try:
                await read_batch(nodes)
            except (RuntimeError, ValueError) as exc:
                if not variable_metadata_error(exc):
                    raise
                for key, ref in nodes.items():
                    try:
                        await read_batch({key: ref})
                    except (RuntimeError, ValueError) as node_error:
                        if ref.NodeClass != ua.NodeClass.Variable or not variable_metadata_error(node_error):
                            raise
                        checkpoint.exclude(key, str(node_error))
                        LOG.warning('Excluded variable; continuing export: %s', node_error)
            captured += len(nodes)

        await self.collect(self.selections(paths), progress, checkpoint, capture=capture)
        checkpoint.mark_captured()

    @staticmethod
    async def export_from_checkpoint(checkpoint, paths, args, progress):
        progress('Reading only from the local checkpoint…')
        job = BrowserSession()
        identity = checkpoint.header['identity']
        job.namespaces = identity['namespaces']
        job.plant_ns = identity['plant_ns']
        job.session = OfflineCheckpointSession()
        job.exporter = SimpleNamespace(client=SimpleNamespace(uaclient=job.session), args=args,
                                       read_policy=ReadBatchPolicy(args.read_batch_size))
        return await job.export(job.selections(paths), progress=progress, checkpoint=checkpoint,
                                **checkpoint.header['options'])

    async def resume_export(self, path, args, progress):
        with GuiCheckpoint(path) as checkpoint:
            header = checkpoint.header
            paths = decode_paths(header)
            options = header['options']
            try:
                return await BrowserSession.export_from_checkpoint(checkpoint, paths, args, progress)
            except MissingCheckpointData as missing:
                protocol = getattr(getattr(self, 'session', None), 'protocol', None)
                if (self.exporter is None or self.root is None or protocol is None
                        or protocol.state != protocol.OPEN
                        or saved_endpoint(self.exporter.args.serverUrl) != header['endpoint']):
                    raise MissingCheckpointData(f'{missing}\n\nConnect to {header["endpoint"]} and resume again '
                                                'to collect the missing data.') from missing
                if self.identity() != header['identity']:
                    raise ValueError(f'{missing}\n\nThe connected server or OPC UA username does not match this checkpoint.') from missing
            progress('Collecting missing checkpoint data from the connected server…')
            job = BrowserSession()
            job.namespaces, job.plant_ns = self.namespaces, self.plant_ns
            job.session = GuiResumeSession(self.session, self.plant_ns, paths, self.root)
            job.exporter = SimpleNamespace(client=SimpleNamespace(uaclient=job.session), args=args,
                                           read_policy=ReadBatchPolicy(args.read_batch_size))
            await job.capture_during_discovery(paths, checkpoint, options, progress)
            return await job.export_from_checkpoint(checkpoint, paths, args, progress)

    async def export(self, selections, folder, path, fmt, namespace, zero_prefix, progress,
                     full_references=False, xml_profile=PLANT_URI, checkpoint=None):
        nodes, parents = await self.collect(selections, progress, checkpoint)
        excluded = checkpoint.excluded() if checkpoint else {}
        for key in excluded:
            nodes.pop(key, None)
            parents.pop(key, None)
        for ref, _ in selections:
            wrapper = local_id(ref.NodeId)
            if self.is_browse_wrapper(ref):
                nodes.pop(wrapper, None)
                parents.pop(wrapper, None)
        source_namespaces = {ref.NodeId.NamespaceIndex for ref in nodes.values()}
        if len(source_namespaces) != 1 or 0 in source_namespaces:
            raise ValueError('Select tags from one custom OPC UA namespace for a FactoryTalk Optix export.')
        source_namespace = next(iter(source_namespaces))
        cache = checkpoint.cache if checkpoint else None
        if fmt == 'yaml':
            variables = [ref.NodeId for ref in nodes.values() if ref.NodeClass == ua.NodeClass.Variable]
            if not variables:
                raise ValueError('The selected branch has no variables to write to YAML.')
            for node in variables:
                if not isinstance(node.Identifier, str):
                    raise ValueError(f'{node.to_string()} needs XML export. YAML expects string NodeIds.')
            progress('Reading YAML types and ranks', 0, len(variables) * 2)
            rows = await read_types(self.exporter, variables, self.plant_ns,
                                    progress=lambda done, total: progress('Reading YAML types and ranks', done, total),
                                    cache=cache)
            if checkpoint:
                checkpoint.mark_captured()
            progress('Formatting YAML…')
            output = yaml_fragment(rows, namespace, folder, zero_prefix and self.plant_ns is not None).encode('utf-8')
            count = len(variables)
        else:
            progress(f'Reading XML metadata for {len(nodes)} selected nodes…')
            owner = self.xml_owner(nodes, parents, cache)
            if not full_references:
                seed_hierarchy(owner, nodes, parents, self.cache)
            selected_nodes = await owner.prepare(list(nodes), read_batch_size=self.exporter.args.read_batch_size,
                                                 progress=progress)
            if checkpoint:
                checkpoint.mark_captured()
            progress('Formatting XML', 0, len(nodes))
            writer = XmlExporter(owner, strict=True, namespace_array=self.namespaces,
                                 progress_callback=lambda index: progress('Formatting XML', index + 1, len(nodes)))
            await writer.build_etree(selected_nodes)
            progress('Finalizing XML layout…')
            root = ET.fromstring(ET.tostring(writer.etree.getroot()))
            roots = {key for key, parent in parents.items() if parent not in nodes}
            trim_xml(root, roots, parents)
            if not full_references:
                count = format_direct_selection(root, roots, strip_project_prefix=self.plant_ns is not None)['nodes']
            else:
                count = len(nodes)
            apply_xml_profile(root, xml_profile, source_namespace)
            output = pretty_xml(root)
        progress('Saving file…')
        atomic_write(path, output)
        report_path = Path(str(path) + '.issues.json')
        atomic_write(report_path, json.dumps({'excluded_count': len(excluded),
                     'excluded_variables': excluded}, indent=2).encode('utf-8'))
        return count


class Tooltip:
    def __init__(self, widget, description):
        self.widget = widget
        self.description = description
        self.text = None
        self.timer = None
        self.popup = None
        widget.bind('<Enter>', self.move, add='+')
        widget.bind('<Motion>', self.move, add='+')
        widget.bind('<Leave>', self.hide, add='+')
        widget.bind('<ButtonPress>', self.hide, add='+')
        widget.bind('<Destroy>', self.hide, add='+')

    def move(self, event):
        text = self.description(event) if callable(self.description) else self.description
        if text != self.text:
            self.hide()
            self.text = text
            if text:
                self.timer = self.widget.after(550, self.show)

    def show(self):
        self.timer = None
        if not self.text:
            return
        x, y = self.widget.winfo_pointerxy()
        self.popup = tk.Toplevel(self.widget)
        self.popup.withdraw()
        self.popup.overrideredirect(True)
        ttk.Label(self.popup, text=self.text, wraplength=350, padding=(9, 6),
                  relief='solid', borderwidth=1).pack()
        self.popup.update_idletasks()
        x = max(0, min(x + 12, self.widget.winfo_screenwidth() - self.popup.winfo_reqwidth()))
        height = self.popup.winfo_reqheight()
        y = y + 18 if y + 18 + height <= self.widget.winfo_screenheight() else max(0, y - height - 8)
        self.popup.geometry(f'+{x}+{y}')
        self.popup.deiconify()

    def hide(self, _event=None):
        if self.timer is not None:
            self.widget.after_cancel(self.timer)
            self.timer = None
        if self.popup is not None:
            if self.popup.winfo_exists():
                self.popup.destroy()
            self.popup = None
        self.text = None


def hint(widget, description):
    widget.help_tip = Tooltip(widget, description)
    return widget


class TagBrowser:
    def __init__(self, window, endpoint):
        self.window = window
        self.session = BrowserSession()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.pending = None
        self.active_task = None
        self.stop_requested = threading.Event()
        self.closing = False
        self.checkpoint_directory = Path.cwd()
        self.kepserver_namespace = 2
        self.refs = {}
        self.loaded = set()
        self.progress = ('', None, None, monotonic(), monotonic(), 0)
        self.last_phase_eta = None
        window.title('Plant SCADA Tag Browser')
        if window.tk.call('tk', 'windowingsystem') == 'win32':
            try:
                icon = Path(__file__).resolve().parent / 'branding' / 'ryu091.ico'
                if not icon.is_file():
                    icon = Path(__file__).resolve().with_suffix('.ico')
                window.iconbitmap(default=str(icon))
                window.iconbitmap(str(icon))
            except tk.TclError as exc:
                LOG.warning('Unable to load the Tag Browser icon: %s', exc)
        window.geometry('1010x690')
        window.minsize(760, 440)
        window.protocol('WM_DELETE_WINDOW', self.close)

        from OfflineBrowser import OfflineBrowser
        self.sources = ttk.Notebook(window)
        self.sources.pack(fill='both', expand=True)
        live = ttk.Frame(self.sources)
        self.sources.add(live, text='Live OPC UA')
        self.offline = OfflineBrowser(self.sources, hint)
        self.sources.add(self.offline, text='Offline Plant SCADA')

        top = ttk.Frame(live, padding=12)
        top.pack(fill='x')
        top.columnconfigure(1, weight=1)
        self.endpoint = self.entry(top, 'OPC UA endpoint', 0,
                                   'Server address, including the port and any endpoint path. It starts with opc.tcp://.',
                                   endpoint)
        self.cert_dir = self.entry(top, 'Certificate folder', 1,
                                   'Location of the client certificate and private key used for secure connections.', 'certs')
        self.username = self.entry(top, 'Username', 2,
                                   'OPC UA login account. Leave blank when connecting anonymously.')
        self.password = self.entry(top, 'Password', 3,
                                   'Password for the OPC UA account. It is never saved in an export checkpoint.', show='*')
        self.namespace = self.entry(top, 'Optix namespace', 4,
                                    'Local namespace index used in the exported YAML. Match the index in your Optix project.', '9')
        self.xml_profile = tk.StringVar(value=PLANT_URI)
        xml_tip = 'Namespace URI and model name written by the regular XML export options for FactoryTalk Optix.'
        hint(ttk.Label(top, text='XML namespace URI'), xml_tip).grid(row=5, column=0, sticky='w', padx=(0, 12), pady=3)
        hint(ttk.Combobox(top, textvariable=self.xml_profile, values=XML_PROFILES, state='readonly'), xml_tip).grid(
             row=5, column=1, sticky='ew', pady=3)
        self.security_mode = tk.StringVar(value=SECURE)
        security_tip = 'Match the server endpoint. Choose Basic256Sha256 / Sign & Encrypt for secure Plant SCADA, or None / Anonymous for an unsecured anonymous endpoint.'
        hint(ttk.Label(top, text='Connection security'), security_tip).grid(row=6, column=0, sticky='w', padx=(0, 12), pady=3)
        hint(ttk.Combobox(top, textvariable=self.security_mode, values=(SECURE, ANONYMOUS), state='readonly'),
             security_tip).grid(row=6, column=1, sticky='ew', pady=3)
        self.connect_button = ttk.Button(top, text='Connect', command=self.connect)
        hint(self.connect_button, 'Connect using the settings above and load the root of the tag tree.')
        self.connect_button.grid(row=0, column=2, sticky='ew', padx=(10, 0))
        self.resume_button = ttk.Button(top, text='Resume Export…', command=self.resume)
        hint(self.resume_button, 'Open a .resume.sqlite checkpoint. The exporter uses saved data first and reads missing records only if connected to the original server.')
        self.resume_button.grid(row=4, column=2, sticky='ew', padx=(10, 0))
        hint(ttk.Button(top, text='Open AVEVA Rejected Certs', command=self.open_rejected_certs),
             'Open the local AVEVA folder where Plant SCADA places rejected client certificates.').grid(
                 row=5, column=2, sticky='ew', padx=(10, 0), pady=3)
        hint(ttk.Button(top, text='Browse…', command=self.choose_certs), 'Choose the client certificate folder.').grid(
             row=1, column=2, sticky='ew', padx=(10, 0))
        self.zero = tk.BooleanVar(value=True)
        self.compat = tk.BooleanVar(value=True)
        hint(ttk.Checkbutton(top, text='Use 0: Plant SCADA IDs in YAML', variable=self.zero),
             'Write Plant SCADA string identifiers with a 0: prefix in YAML, as used by your Optix mapping.').grid(
                 row=2, column=2, sticky='w', padx=(10, 0))
        hint(ttk.Checkbutton(top, text='Allow bad DataType payloads', variable=self.compat),
             'Use a supported built-in data type when Plant SCADA supplies one with a bad status. The type is logged as unverified.').grid(
                 row=3, column=2, sticky='w', padx=(10, 0))

        tree_tools = ttk.Frame(live, padding=(12, 0, 12, 6))
        tree_tools.pack(fill='x')
        self.expand_all_button = ttk.Button(tree_tools, text='Expand All', command=self.expand_all)
        hint(self.expand_all_button, 'Open every branch under the browse root. Large trees can take time to load.')
        self.expand_all_button.pack(side='left')
        self.expand_selected_button = ttk.Button(tree_tools, text='Expand Selected', command=self.expand_selected)
        hint(self.expand_selected_button, 'Open the selected folders or objects and load their descendants.')
        self.expand_selected_button.pack(side='left', padx=6)
        self.collapse_all_button = ttk.Button(tree_tools, text='Collapse All', command=self.collapse_all)
        hint(self.collapse_all_button, 'Close the branches. Loaded nodes and selected rows stay available.')
        self.collapse_all_button.pack(side='left')
        for button in (self.expand_all_button, self.expand_selected_button, self.collapse_all_button):
            button.state(['disabled'])

        search = ttk.Frame(live, padding=(12, 0, 12, 6))
        search.pack(fill='x')
        self.search_index = {}
        self.matches = []
        self.match_pos = -1
        self.query = tk.StringVar()
        self.match_count = tk.StringVar(value='Loaded rows only')
        tip = ('Search loaded names and NodeIds, including collapsed branches. '
               'Use Expand Selected or Expand All to load more. Enter selects a match.')
        hint(ttk.Label(search, text='Find tag'), tip).pack(side='left')
        self.find_entry = ttk.Entry(search, textvariable=self.query)
        hint(self.find_entry, tip).pack(side='left', fill='x', expand=True, padx=6)
        hint(ttk.Label(search, textvariable=self.match_count, width=23), tip).pack(side='left')
        for title, action, help_text in (
                ('Previous', lambda: self.find_match(-1), 'Select previous match (Shift+Enter).'),
                ('Next', self.find_match, 'Select next match (Enter).'),
                ('Clear', lambda: self.query.set(''), 'Clear search and keep selection (Esc).')):
            hint(ttk.Button(search, text=title, command=action), help_text).pack(side='left', padx=2)
        window.bind('<Control-f>', self.focus_search)
        self.find_entry.bind('<Return>', lambda event: self.find_match())
        self.find_entry.bind('<Shift-Return>', lambda event: self.find_match(-1))
        self.find_entry.bind('<Escape>', lambda event: self.query.set(''))
        self.query.trace_add('write', self.refresh_search)
        self.refresh_search()

        panel = ttk.Frame(live, padding=(12, 0, 12, 0))
        panel.pack(fill='both', expand=True)
        panel.rowconfigure(0, weight=1)
        panel.columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(panel, columns=('kind', 'id'), selectmode='extended')
        self.tree.heading('#0', text='OPC UA address space')
        self.tree.heading('kind', text='Node class')
        self.tree.heading('id', text='Server NodeId')
        self.tree.column('#0', width=310, minwidth=180)
        self.tree.column('kind', width=90, stretch=False)
        self.tree.column('id', width=540, minwidth=180)
        self.tree.grid(row=0, column=0, sticky='nsew')
        ybar = ttk.Scrollbar(panel, orient='vertical', command=self.tree.yview)
        ybar.grid(row=0, column=1, sticky='ns')
        xbar = ttk.Scrollbar(panel, orient='horizontal', command=self.tree.xview)
        xbar.grid(row=1, column=0, sticky='ew')
        self.tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        hint(self.tree, self.tree_tip)
        self.tree.tag_configure('Variable', foreground='#176548')
        self.tree.bind('<<TreeviewOpen>>', self.expand)
        self.tree.bind('<Button-3>', self.context)
        self.status = tk.StringVar(value='Connect, expand a branch, then right-click a node to export.')
        self.selection_count = tk.StringVar(value='0 rows selected')
        footer = ttk.Frame(live, padding=(12, 8))
        footer.pack(fill='x')
        footer.columnconfigure(0, weight=1)
        hint(ttk.Label(footer, textvariable=self.status, wraplength=550),
             'Shows the current operation, its result, or an error.').grid(row=0, column=0, sticky='w')
        hint(ttk.Label(footer, textvariable=self.selection_count),
             'Number of selected OPC UA rows, including selected rows inside collapsed folders.').grid(
                 row=1, column=0, sticky='w', pady=(3, 0))
        self.tree.bind('<<TreeviewSelect>>', self.update_tree_controls)
        self.progress_bar = ttk.Progressbar(footer, length=150, maximum=100)
        hint(self.progress_bar, 'Progress of the current step. The bar animates when the total is unknown.')
        self.progress_bar.grid(row=0, column=1, padx=10)
        self.elapsed_time = tk.StringVar(value='Elapsed —')
        self.timing = tk.StringVar(value='Phase ETA —')
        hint(ttk.Label(footer, textvariable=self.elapsed_time, width=22),
             'Total time spent on the current or most recent operation.').grid(row=0, column=2, sticky='w')
        hint(ttk.Label(footer, textvariable=self.timing, width=22),
             'Estimated time remaining for the current step. After it finishes, the last available estimate is shown.').grid(
                 row=1, column=2, sticky='w')
        self.stop_button = ttk.Button(footer, text='Stop', width=8, command=self.stop)
        hint(self.stop_button, 'Stop the current operation. Any export progress already written to the checkpoint is kept.')
        self.stop_button.grid(row=0, column=3, padx=(8, 0))
        self.stop_button.state(['disabled'])

    def report(self, message, done=None, total=None):
        if self.stop_requested.is_set():
            raise asyncio.CancelledError
        previous, _, previous_total, started, _, baseline = self.progress
        now = monotonic()
        if (message, total) != (previous, previous_total):
            started, baseline = now, done or 0
        self.progress = (message, done, total, started, now, baseline)

    def render_progress(self, started):
        message, done, total, phase_started, measured, baseline = self.progress
        self.elapsed_time.set(f'Elapsed {duration(monotonic() - started)}')
        if not total:
            if str(self.progress_bar['mode']) != 'indeterminate':
                self.progress_bar.configure(mode='indeterminate')
                self.progress_bar.start(15)
            self.status.set(message)
            self.timing.set('Phase ETA —')
            return
        if str(self.progress_bar['mode']) != 'determinate':
            self.progress_bar.stop()
            self.progress_bar.configure(mode='determinate')
        self.progress_bar['value'] = done / total * 100
        self.status.set(f'{message} ({done:,}/{total:,})')
        phase_elapsed = measured - phase_started
        if baseline < done < total and phase_elapsed >= 2:
            remaining = phase_elapsed * (total - done) / (done - baseline)
            self.last_phase_eta = duration(remaining)
            self.timing.set(f'Phase ETA {self.last_phase_eta}')
        else:
            self.timing.set('Phase ETA —')

    @staticmethod
    def entry(frame, name, row, description, value='', **options):
        hint(ttk.Label(frame, text=name), description).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=3)
        variable = tk.StringVar(value=value)
        hint(ttk.Entry(frame, textvariable=variable, **options), description).grid(row=row, column=1, sticky='ew', pady=3)
        return variable

    def tree_tip(self, event):
        if self.tree.identify_region(event.x, event.y) != 'heading':
            return None
        return {
            '#0': 'Browse server objects and tags. Ctrl-click selects separate rows, Shift-click selects a range, and right-click opens export options.',
            '#1': 'OPC UA node class, such as Object for a branch or Variable for a tag or property.',
            '#2': 'The node identifier on the connected OPC UA server, including its namespace index.',
        }.get(self.tree.identify_column(event.x))

    def choose_certs(self):
        folder = filedialog.askdirectory(parent=self.window, initialdir=self.cert_dir.get())
        if folder:
            self.cert_dir.set(folder)

    def open_rejected_certs(self):
        if not AVEVA_REJECTED_CERTS.is_dir():
            messagebox.showinfo('AVEVA rejected certificates',
                                f'Folder not found on this PC:\n{AVEVA_REJECTED_CERTS}', parent=self.window)
            return
        try:
            os.startfile(AVEVA_REJECTED_CERTS)
        except OSError as exc:
            messagebox.showerror('AVEVA rejected certificates', str(exc), parent=self.window)

    def submit(self, coroutine, description, on_success, on_error=None, on_tick=None):
        started = monotonic()
        self.last_phase_eta = None
        self.stop_requested.clear()
        self.report(description)
        self.connect_button.state(['disabled'])
        for button in (self.expand_all_button, self.expand_selected_button, self.collapse_all_button):
            button.state(['disabled'])
        self.resume_button.state(['disabled'])
        self.stop_button.state(['!disabled'])

        async def run():
            self.active_task = asyncio.current_task()
            try:
                if self.stop_requested.is_set():
                    coroutine.close()
                    raise asyncio.CancelledError
                return await coroutine
            finally:
                self.active_task = None

        self.pending = asyncio.run_coroutine_threadsafe(run(), self.loop)

        def poll():
            if self.closing:
                return
            if not self.stop_requested.is_set():
                self.render_progress(started)
            finished = self.pending.done()
            has_more_updates = on_tick() if on_tick is not None else False
            if not finished or has_more_updates:
                self.window.after(100, poll)
                return
            task, self.pending = self.pending, None
            self.progress_bar.stop()
            self.progress_bar.configure(mode='determinate', value=0)
            self.elapsed_time.set(f'Elapsed {duration(monotonic() - started)}')
            self.timing.set(f'Last phase ETA {self.last_phase_eta}' if self.last_phase_eta else 'Phase ETA —')
            self.connect_button.state(['!disabled'])
            self.resume_button.state(['!disabled'])
            self.stop_button.state(['disabled'])
            try:
                on_success(task.result())
            except CancelledError:
                if on_error:
                    on_error()
                self.status.set('Stopped. Select a node to continue.')
            except Exception as exc:
                if on_error:
                    on_error()
                detail = str(exc) or type(exc).__name__
                self.status.set(f'Failed: {detail}')
                messagebox.showerror('Plant SCADA Tag Browser', detail, parent=self.window)
            finally:
                self.update_tree_controls()

        poll()

    def stop(self):
        if self.pending is None or self.pending.done() or self.stop_requested.is_set():
            return
        self.stop_requested.set()
        self.stop_button.state(['disabled'])
        self.status.set('Stopping current operation…')
        self.timing.set('Phase ETA —')

        def cancel_active_task():
            if self.active_task is not None:
                self.active_task.cancel()

        self.loop.call_soon_threadsafe(cancel_active_task)

    def connect(self):
        if self.pending:
            return
        endpoint = self.endpoint.get().strip()
        if not endpoint.startswith('opc.tcp://'):
            messagebox.showerror('OPC UA endpoint', 'Enter an opc.tcp:// endpoint.', parent=self.window)
            return
        self.tree.delete(*self.tree.get_children())
        self.refs.clear()
        self.search_index.clear()
        self.query.set('')
        self.loaded.clear()
        self.update_tree_controls()
        args = self.connection_args(endpoint)

        def ready(ref):
            root = self.tree.insert('', 'end', text='Root', open=True)
            if local_id(ref.NodeId) == OBJECTS:
                self.insert(root, ref)
                self.xml_profile.set('KEPServerEnterprise')
            else:
                objects = self.tree.insert(root, 'end', text='Objects', open=True)
                self.insert(objects, ref)
                self.xml_profile.set(PLANT_URI)
            self.status.set(f'Connected. Expand {label(ref)} to load its children.')

        self.submit(self.session.connect(args), 'Connecting to Plant SCADA…', ready)

    def connection_args(self, endpoint):
        return SimpleNamespace(serverUrl=endpoint, username=self.username.get(), password=self.password.get(),
                               cert_dir=self.cert_dir.get(), certificate=None, private_key=None,
                               request_timeout=30, read_batch_size=16, browse_workers=2, export_workers=2,
                               allow_bad_datatype=self.compat.get(), security_mode=self.security_mode.get())

    def resume(self):
        if self.pending:
            return
        path = filedialog.askopenfilename(parent=self.window, title='Open an export checkpoint',
                                          initialdir=self.checkpoint_directory,
                                          filetypes=[('Export checkpoints', '*.resume.sqlite')])
        if not path:
            return
        self.checkpoint_directory = Path(path).parent
        args = self.connection_args(self.endpoint.get().strip())
        try:
            with GuiCheckpoint(path) as checkpoint:
                self.resume_output = checkpoint.header['options']['path']
        except Exception as exc:
            messagebox.showerror('Export checkpoint', str(exc), parent=self.window)
            return
        self.submit(self.session.resume_export(path, args, self.report),
                    'Opening saved export…',
                    lambda count: self.export_done(count, None))

    def focus_search(self, event):
        if self.sources.select() == str(self.offline):
            return self.offline.focus_search()
        self.find_entry.focus_set()
        self.find_entry.selection_range(0, 'end')
        return 'break'

    def refresh_search(self, *_):
        self.needle = self.query.get().strip().casefold()
        self.matches = [row for row, text in self.search_index.items()
                        if self.needle in text] if self.needle else []
        self.match_pos = -1
        self.show_match_count()

    def show_match_count(self):
        if not self.needle:
            self.match_count.set('Loaded rows only')
        elif self.match_pos < 0:
            self.match_count.set(f'{len(self.matches):,} loaded matches')
        else:
            self.match_count.set(f'{self.match_pos + 1:,} of {len(self.matches):,} loaded')

    def find_match(self, step=1):
        if not self.matches:
            return
        if self.match_pos < 0:
            self.match_pos = 0 if step > 0 else len(self.matches) - 1
        else:
            self.match_pos = (self.match_pos + step) % len(self.matches)
        row = self.matches[self.match_pos]
        self.tree.see(row)
        self.tree.focus(row)
        self.tree.selection_set(row)
        self.show_match_count()

    def insert(self, parent, ref):
        kind = ua.NodeClass(ref.NodeClass).name
        name, node_id = label(ref), local_id(ref.NodeId)
        item = self.tree.insert(parent, 'end', text=name, values=(kind, node_id), tags=(kind,))
        self.refs[item] = ref
        text = '\n'.join((name, ref.BrowseName.Name or '', node_id)).casefold()
        self.search_index[item] = text
        if self.needle and self.needle in text:
            self.matches.append(item)
            self.show_match_count()
        if ref.NodeClass in CONTAINERS:
            self.tree.insert(item, 'end', text='Expand to load…')
        return item

    def expand(self, _event):
        item = self.tree.focus()
        if item not in self.refs or item in self.loaded:
            return
        if self.pending:
            self.window.after_idle(lambda: self.tree.item(item, open=False) if self.tree.exists(item) else None)
            return

        def populate(children):
            self.populate_children(item, children)
            self.status.set(f'{label(self.refs[item])}: {len(children)} children.')

        self.submit(self.session.children(self.refs[item]), 'Browsing children…', populate,
                    lambda: self.tree.item(item, open=False))

    def populate_children(self, item, children):
        if item not in self.loaded:
            self.tree.delete(*self.tree.get_children(item))
            for child in children:
                self.insert(item, child)
            self.loaded.add(item)
        return self.tree.get_children(item)

    def top_selected(self, items):
        selected = set(items)
        for item in items:
            ancestor = self.tree.parent(item)
            while ancestor and ancestor not in selected:
                ancestor = self.tree.parent(ancestor)
            if not ancestor:
                yield item

    def selected_rows(self):
        return tuple(row for row in self.tree.selection() if row in self.refs)

    def update_tree_controls(self, _event=None):
        selected = self.selected_rows()
        count = len(selected)
        noun = 'row' if count == 1 else 'rows'
        self.selection_count.set(f'{count:,} {noun} selected')
        available = self.pending is None and bool(self.refs)
        has_selected_branch = any(self.refs[row].NodeClass in CONTAINERS for row in selected)
        for button, enabled in (
                (self.expand_all_button, available),
                (self.expand_selected_button, available and has_selected_branch),
                (self.collapse_all_button, available and bool(self.loaded))):
            button.state(['!disabled' if enabled else 'disabled'])

    def expand_all(self):
        if self.refs:
            self.expand_branches((next(iter(self.refs)),))

    def expand_selected(self):
        self.expand_branches(self.selected_rows())

    def collapse_all(self):
        if self.pending:
            return
        for row in self.loaded:
            self.tree.item(row, open=False)
        self.status.set('Collapsed all branches.')

    def expand_branches(self, candidates):
        if self.pending:
            return
        branches = [row for row in self.top_selected(candidates) if self.refs[row].NodeClass in CONTAINERS]
        if not branches:
            self.status.set('Select an object or folder to expand.')
            return
        updates = SimpleQueue()
        rows = {(index,): row for index, row in enumerate(branches)}
        roots = [(token, self.refs[row], frozenset()) for token, row in rows.items()]

        async def browse_all():
            pending = deque(roots)
            count = 0
            while pending:
                token, ref, ancestors = pending.popleft()
                key = local_id(ref.NodeId)
                children = await self.session.children(ref)
                count += 1
                self.report(f'Expanded {count:,} branches…')
                lineage = ancestors | {key}
                expandable = []
                for index, child in enumerate(children):
                    if child.NodeClass in CONTAINERS and local_id(child.NodeId) not in lineage:
                        expandable.append(index)
                        pending.append((token + (index,), child, lineage))
                updates.put((token, children, expandable))
            return count

        def show_updates():
            for _ in range(32):
                try:
                    token, children, expandable = updates.get_nowait()
                except Empty:
                    return False
                row = rows.pop(token)
                child_rows = self.populate_children(row, children)
                self.tree.item(row, open=True)
                for index in expandable:
                    rows[token + (index,)] = child_rows[index]
            return not updates.empty()

        self.submit(browse_all(), 'Expanding branches…',
                    lambda count: self.status.set(f'Expanded {count:,} branches.'), on_tick=show_updates)

    def context(self, event):
        item = self.tree.identify_row(event.y)
        if self.pending or item not in self.refs:
            return
        self.tree.focus(item)
        if item not in self.tree.selection():
            self.tree.selection_set(item)
        selected = self.selected_rows()
        menu = tk.Menu(self.window, tearoff=False)
        menu.add_command(label='Export to YAML…', command=lambda: self.save(selected, 'yaml'))
        menu.add_command(label='Export to XML…', command=lambda: self.save(selected, 'xml'))
        menu.add_command(label='Export to XML with full references…',
                         command=lambda: self.save(selected, 'xml', full_references=True))
        menu.add_command(label='Export KEPServer XML…', command=lambda: self.save_kepserver(selected))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def save_kepserver(self, items):
        namespace = simpledialog.askinteger('KEPServer XML', 'Server namespace index (same as --namespace):',
                                            initialvalue=self.kepserver_namespace, minvalue=1, maxvalue=65535,
                                            parent=self.window)
        if namespace is None:
            return
        self.kepserver_namespace = namespace
        path = filedialog.asksaveasfilename(parent=self.window, title='Export selected KEPServer nodes',
                                            initialfile=f'export-ns{namespace}-optix.xml',
                                            defaultextension='.xml', filetypes=[('XML', '*.xml')])
        if not path:
            return
        selections = [self.refs[row] for row in self.top_selected(items)]

        def done(result):
            count, failures = result
            if failures:
                self.progress_bar['value'] = 100
                self.status.set(f'Wrote {count:,} XML nodes with {failures:,} node read errors.')
                messagebox.showwarning('KEPServer export completed with errors',
                                       f'Saved {path}\n{failures:,} nodes encountered read errors. '
                                       'See PowerShell for details before using the file.', parent=self.window)
            else:
                self.export_done(count, path)

        from NodeXmlExporterOptix import export_kepserver_selection

        self.submit(export_kepserver_selection(self.session.exporter.client, selections, path, namespace, self.report),
                    'Exporting selected KEPServer nodes…', done)

    def save(self, items, fmt, full_references=False):
        try:
            namespace = int(self.namespace.get()) if fmt == 'yaml' else 0
            if fmt == 'yaml' and not 1 <= namespace <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror('Optix namespace', 'Enter the Optix namespace index from 1 to 65535.', parent=self.window)
            return
        item = items[0]
        ref = self.refs[item]
        title = label(ref) if len(items) == 1 else f'{len(items)} selected rows'
        safe_name = (''.join(c if c.isalnum() or c in '-_.' else '_' for c in title).strip('.')
                     if len(items) == 1 else 'SelectedTags') or 'selection'
        path = filedialog.asksaveasfilename(parent=self.window, title=f'Export {title}',
                                            initialfile=f'{safe_name}.{fmt}', defaultextension=f'.{fmt}',
                                            filetypes=[(fmt.upper(), f'*.{fmt}')])
        if not path:
            return
        paths = []
        for row in self.top_selected(items):
            chain = []
            while row in self.refs:
                chain.append(self.refs[row])
                row = self.tree.parent(row)
            paths.append(list(reversed(chain)))
        if len(items) > 1:
            folder = 'SelectedTags'
        else:
            folder = label(ref) if ref.NodeClass in CONTAINERS else self.tree.item(self.tree.parent(item), 'text')
        self.session.exporter.args.allow_bad_datatype = self.compat.get()
        self.checkpoint_directory = Path(path).parent
        options = dict(folder=folder, path=path, fmt=fmt, namespace=namespace, zero_prefix=self.zero.get(),
                       full_references=full_references, xml_profile=self.xml_profile.get())
        self.submit(self.session.start_export(paths, options, self.report),
                    f'Exporting {title}…',
                    lambda count: self.export_done(count, path))

    def export_done(self, count, path):
        if path is None and hasattr(self, 'resume_output'):
            path = self.resume_output
        self.progress_bar['value'] = 100
        destination = f' to {Path(path).name}' if path else ''
        self.status.set(f'Exported {count} nodes{destination}.')
        message = f'Exported {count} nodes to\n{path}' if path else f'Finished the saved export of {count} nodes.'
        if path:
            report_path = Path(str(path) + '.issues.json')
            if report_path.is_file():
                excluded_count = json.loads(report_path.read_text()).get('excluded_count', 0)
                if excluded_count:
                    self.status.set(f'Exported {count} nodes. {excluded_count} variables excluded; see issues report.')
                    messagebox.showwarning('Export completed with exclusions',
                                           f'{message}\n\n{excluded_count} variables could not be exported.\n'
                                           f'Review {report_path}', parent=self.window)
                    return
        messagebox.showinfo('Export complete', message, parent=self.window)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.offline.shutdown()
        if self.pending is not None:
            self.pending.cancel()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.window.destroy()

    def cleanup(self):
        # The UI has exited. Drain cancellation and disconnect on the owning event loop.
        async def finish():
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=2)
            await asyncio.wait_for(self.session.close(), 3)

        if self.thread.is_alive():
            self.thread.join()
        try:
            self.loop.run_until_complete(finish())
        except Exception as exc:
            LOG.debug('Session shutdown: %s', exc)
        finally:
            self.loop.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default='opc.tcp://127.0.0.1:48031/plantscada')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('asyncua').setLevel(logging.WARNING)
    window = tk.Tk()
    app = TagBrowser(window, args.endpoint)
    try:
        window.mainloop()
    finally:
        app.close()
        app.cleanup()
    return 0
