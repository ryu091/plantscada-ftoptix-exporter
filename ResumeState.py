"""Durable, single-writer checkpoint and local NodeSet assembly."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

SCHEMA = 1
VERSION = '3.0'
NS = 'http://opcfoundation.org/UA/2011/03/UANodeSet.xsd'
Q = '{' + NS + '}'
ET.register_namespace('', NS)
ET.register_namespace('uax', 'http://opcfoundation.org/UA/2008/02/Types.xsd')
ET.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


class ResumeStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.path = self.directory / 'checkpoint.json'
        self.lock = None

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = (self.directory / 'export.lock').open('a+b')
        try:
            if os.fstat(self.lock.fileno()).st_size == 0:
                self.lock.write(b'0')
                self.lock.flush()
            self.lock.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lock.close()
            raise RuntimeError('Another exporter owns this resume directory') from exc
        return self

    def __exit__(self, *args):
        self.lock.close()  # OS releases the lock, including after process termination.

    def save(self, state):
        validate_state(state)
        atomic_write(self.path, encode({'sha256': digest(encode(state)), 'state': state}))

    def load(self):
        envelope = json.loads(self.path.read_bytes())
        state = envelope['state']
        if digest(encode(state)) != envelope['sha256']:
            raise ValueError('Checkpoint checksum mismatch; refusing unsafe resume')
        validate_state(state)
        return state

    def reset(self):
        # Delete only exporter-owned files, never recursively delete the user's directory.
        for path in self.directory.iterdir():
            if path.name in ('checkpoint.json', 'metadata.sqlite', 'metadata.sqlite-journal') or (
                path.name.startswith('chunk-') and path.suffix == '.xml'
            ) or (path.name.startswith(('checkpoint.json.', 'chunk-')) and path.suffix == '.tmp'):
                if path.is_file() and not path.is_symlink():
                    path.unlink()

    def chunk_path(self, index):
        return self.directory / f'chunk-{index:06d}.xml'

    def write_chunk(self, state, index, data, expected_ids):
        check_chunk(data, expected_ids)
        atomic_write(self.chunk_path(index), data)
        state['chunks'][str(index)] = digest(data)
        self.save(state)  # A crash before this commit simply retries the orphan chunk.

    def read_chunk(self, state, index, expected_ids):
        data = self.chunk_path(index).read_bytes()
        if digest(data) != state['chunks'][str(index)]:
            raise ValueError(f'Chunk {index + 1} checksum mismatch; reset is required')
        check_chunk(data, expected_ids)
        return data


def validate_state(state):
    if state.get('schema') != SCHEMA or state.get('version') != VERSION:
        raise ValueError('Incompatible exporter/checkpoint version; use --reset-resume')
    discovered = set(state['discovered'])
    processed = set(state['processed'])
    pending = set(state['pending'])
    if len(discovered) != len(state['discovered']) or len(processed) != len(state['processed']):
        raise ValueError('Duplicate checkpoint NodeIds')
    if pending != discovered - processed or not processed <= discovered:
        raise ValueError('Invalid processed/pending checkpoint partition')
    if len(pending) != len(state['pending']) or not set(state['failed']) <= pending:
        raise ValueError('Invalid failed/pending state')
    if set(state['branches']) != processed:
        raise ValueError('Missing processed branch fingerprints')
    if state['browse_complete'] != (not pending):
        raise ValueError('Invalid browse completion flag')
    if state['chunks'] and not state['browse_complete']:
        raise ValueError('Chunks exist before browsing completed')
    if len(set(state['export_ids'])) != len(state['export_ids']):
        raise ValueError('Duplicate export NodeIds')
    if not set(state['export_ids']) <= discovered:
        raise ValueError('Export includes undiscovered nodes')
    count = (len(state['export_ids']) + state['options']['chunk_size'] - 1) // state['options']['chunk_size']
    if not set(state['chunks']) <= {str(i) for i in range(count)}:
        raise ValueError('Invalid chunk index')
    if state['complete'] and (not count or len(state['chunks']) != count):
        raise ValueError('Invalid final completion flag')


def check_chunk(data, expected_ids):
    root = ET.fromstring(data)
    if root.tag != Q + 'UANodeSet':
        raise ValueError('Not a UANodeSet')
    ids = [el.get('NodeId') for el in root if el.get('NodeId') is not None]
    if ids != expected_ids:
        raise ValueError('Chunk node membership/order mismatch (missing or duplicate nodes)')
    for tag in ('NamespaceUris', 'Models', 'Aliases'):
        if len(root.findall(Q + tag)) != 1:
            raise ValueError(f'Invalid chunk {tag} header')
    return root


def merge_chunks(store, state, output, finalizer=None):
    if not state['browse_complete'] or not state['export_ids']:
        raise ValueError('Browse/export is incomplete')
    size = state['options']['chunk_size']
    count = (len(state['export_ids']) + size - 1) // size
    if len(state['chunks']) != count:
        raise ValueError('Export chunks are incomplete')
    final = None
    alias_map = {}
    headers = None
    for index in range(count):
        ids = state['export_ids'][index * size:(index + 1) * size]
        root = check_chunk(store.read_chunk(state, index, ids), ids)
        current = [ET.tostring(root.find(Q + tag)) for tag in ('NamespaceUris', 'Models')]
        if final is None:
            final = ET.Element(root.tag, root.attrib)
            final.append(root.find(Q + 'NamespaceUris'))
            aliases = ET.SubElement(final, Q + 'Aliases')
            final.append(root.find(Q + 'Models'))
            headers = current
        elif current != headers:
            raise ValueError('Chunks have inconsistent namespace/model headers')
        for alias in root.find(Q + 'Aliases'):
            name, value = alias.get('Alias'), alias.text
            if name in alias_map and alias_map[name] != value:
                raise ValueError(f'Conflicting alias: {name}')
            alias_map[name] = value
        for el in root:
            if el.get('NodeId') is not None:
                final.append(el)
    for name, value in sorted(alias_map.items()):
        ET.SubElement(aliases, Q + 'Alias', {'Alias': name}).text = value
    for uri in final.find(Q + 'NamespaceUris'):
        if uri.text == 'KEPServerEX':
            uri.text = 'KEPServerEnterprise'
    uris = [el.text for el in final.find(Q + 'NamespaceUris')]
    if len(uris) != len(set(uris)):
        raise ValueError('Namespace URI collision, including KEPServer replacement')
    data = ET.tostring(final, encoding='utf-8', xml_declaration=True)
    # ElementTree drops unused declarations, including ones used only by QName
    # text/attribute values. Preserve the original writer's standard bindings.
    for prefix, uri in (('uax', 'http://opcfoundation.org/UA/2008/02/Types.xsd'),
                        ('xsi', 'http://www.w3.org/2001/XMLSchema-instance'),
                        ('xsd', 'http://www.w3.org/2001/XMLSchema')):
        if f'xmlns:{prefix}='.encode() not in data:
            data = data.replace(b'<UANodeSet ', f'<UANodeSet xmlns:{prefix}="{uri}" '.encode(), 1)
    ET.fromstring(data)
    if finalizer is not None:
        # Apply presentation only after all immutable chunks have been checked,
        # and before replacing the requested output or marking it complete.
        data = finalizer(data)
        ET.fromstring(data)
    atomic_write(output, data)
    state['complete'] = True
    state['output_sha256'] = digest(data)
    store.save(state)
    return count
