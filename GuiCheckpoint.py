"""Disk checkpoints and session-specific NodeId recovery for GUI exports."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from asyncua import ua

from MetadataCache import MetadataCache, pack, unpack
from NodeXmlExporterOptix_PlantSCADA import local_id
from SessionBrowseRestore import RestoredSession, SessionNodeIds
from UaExportServices import browse_many

SCHEMA = 1


def checkpoint_path(output):
    return Path(str(Path(output).resolve()) + '.resume.sqlite')


def encode_paths(paths):
    return [[pack(ref) for ref in path] for path in paths]


def decode_paths(header):
    return [[unpack(ua.ReferenceDescription, ref) for ref in path] for path in header['paths']]


class MissingCheckpointData(ValueError):
    pass


class OfflineCheckpointSession:
    """Report missing checkpoint records with no connection or fallback."""
    @staticmethod
    def missing(items):
        details = '\n'.join(items[:8])
        if len(items) > 8:
            details += f'\n…and {len(items) - 8} more in this batch.'
        raise MissingCheckpointData(f'The checkpoint is missing required data.\n{details}')

    async def read(self, params):
        self.missing([f'{item.NodeId.to_string()} · {ua.AttributeIds(item.AttributeId).name}'
                      for item in params.NodesToRead])

    async def browse(self, params):
        self.missing([f'{item.NodeId.to_string()} · {ua.BrowseDirection(item.BrowseDirection).name} references'
                      for item in params.NodesToBrowse])


class GuiCheckpoint:
    def __init__(self, path, header=None):
        self.path = Path(path)
        if header is None:
            if not self.path.is_file():
                raise ValueError(f'Checkpoint file not found: {self.path}')
            with closing(sqlite3.connect(self.path)) as reader:
                try:
                    row = reader.execute('SELECT header FROM gui_export').fetchone()
                except sqlite3.Error as exc:
                    raise ValueError('Select a GUI export .resume.sqlite checkpoint.') from exc
            if row is None:
                raise ValueError('The checkpoint has no export settings.')
            header = json.loads(row[0])
            if header.get('schema') != SCHEMA:
                raise ValueError('This GUI checkpoint version is unsupported.')
            self.cache = MetadataCache(self.path, header)
        else:
            if self.path.exists():
                raise ValueError(f'A checkpoint already exists: {self.path.name}. Use Resume Export or choose a new output filename.')
            header = {**header, 'schema': SCHEMA}
            try:
                self.path.touch(exist_ok=False)
            except FileExistsError as exc:
                raise ValueError('A checkpoint already exists. Use Resume Export or choose a new filename.') from exc
            self.cache = MetadataCache(self.path, header)
            try:
                with self.cache.db:
                    self.cache.db.execute('CREATE TABLE gui_export (header TEXT NOT NULL, captured INTEGER NOT NULL)')
                    self.cache.db.execute('INSERT INTO gui_export VALUES (?,0)', (json.dumps(header),))
            except BaseException:
                self.cache.close()
                raise
        self.header = header
        with self.cache.db:
            self.cache.db.execute('CREATE TABLE IF NOT EXISTS excluded_variables (node TEXT PRIMARY KEY, reason TEXT NOT NULL)')

    def excluded(self):
        return dict(self.cache.db.execute('SELECT node, reason FROM excluded_variables ORDER BY node'))

    def exclude(self, node, reason):
        with self.cache.db:
            self.cache.db.execute('INSERT OR REPLACE INTO excluded_variables VALUES (?,?)', (node, reason))

    @property
    def captured(self):
        return bool(self.cache.db.execute('SELECT captured FROM gui_export').fetchone()[0])

    def mark_captured(self):
        with self.cache.db:
            self.cache.db.execute('UPDATE gui_export SET captured=1')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.cache.close()


class GuiResumeSession(RestoredSession):
    """Reacquire changed browse handles only along paths needed for pending reads."""
    def __init__(self, session, plant_ns, paths, live_root):
        root = paths[0][0]
        root_key = local_id(root.NodeId)
        aliases = SessionNodeIds({'identity': {'plant_index': plant_ns, 'root': root_key}, 'discovered': []})
        super().__init__(session, aliases)
        object.__setattr__(self, 'paths', {})
        object.__setattr__(self, 'live_children', {})
        object.__setattr__(self, 'lock', asyncio.Lock())
        for path in paths:
            parent = None
            for ref in path:
                self.register(ref, parent)
                parent = local_id(ref.NodeId)
        if aliases.stable_key(root.NodeId) != aliases.stable_key(live_root.NodeId):
            raise ValueError('BrowseProvider identity changed. Start a new export.')
        aliases.observe(live_root.NodeId)

    def register(self, ref, parent):
        key = local_id(ref.NodeId)
        stable = self.aliases.stable_key(ref.NodeId)
        previous = self.aliases.logical.setdefault(stable, key)
        if previous != key:
            raise ValueError(f'Ambiguous Plant SCADA NodeId in checkpoint: {key}')
        self.paths.setdefault(key, (ref, parent))

    async def resolve(self, key):
        if key not in self.paths or key in self.aliases.saved_to_live:
            return
        saved, parent = self.paths[key]
        if parent is None:
            raise ValueError(f'Cannot restore the saved root {key}.')
        await self.resolve(parent)
        if parent not in self.live_children:
            self.live_children[parent] = (await browse_many(
                self.session, [ua.NodeId.from_string(self.aliases.live_key(parent))]))[0]
        stable = self.aliases.stable_key(saved.NodeId)
        matches = [ref for ref in self.live_children[parent] if self.aliases.stable_key(ref.NodeId) == stable]
        if (len(matches) != 1 or matches[0].NodeClass != saved.NodeClass
                or matches[0].BrowseName != saved.BrowseName):
            raise ValueError(f'Cannot restore {key}. The server branch changed or the node is unavailable.')
        self.aliases.observe(matches[0].NodeId)

    async def ensure(self, nodeids):
        async with self.lock:
            for node in nodeids:
                await self.resolve(local_id(node))

    async def read(self, params):
        await self.ensure(item.NodeId for item in params.NodesToRead)
        return await super().read(params)

    async def browse(self, params):
        await self.ensure(item.NodeId for item in params.NodesToBrowse)
        results = await self.session.browse(self.aliases.convert(params, to_live=True))
        return self.translate_browse(results)

    async def browse_next(self, params):
        results = await self.session.browse_next(params)
        return self.translate_browse(results)

    def translate_browse(self, results):
        for result in results:
            for ref in result.References or ():
                key = self.aliases.logical.get(self.aliases.stable_key(ref.NodeId))
                if key is not None:
                    saved, _ = self.paths[key]
                    if (ref.NodeClass and ref.NodeClass != saved.NodeClass
                            or ref.BrowseName.Name and ref.BrowseName != saved.BrowseName):
                        raise ValueError(f'The server returned a changed node for {key}.')
                    self.aliases.observe(ref.NodeId)
        return self.aliases.convert(results, to_live=False)
