"""Durable XML metadata, keyed by saved NodeId and logical export identity."""
import base64
import hashlib
import json
import sqlite3
from asyncua import ua
from asyncua.ua import ua_binary
from asyncua.common.utils import Buffer


def pack(value):
    return base64.b64encode(ua_binary.struct_to_binary(value)).decode('ascii')


def unpack(kind, value):
    return ua_binary.struct_from_binary(kind, Buffer(base64.b64decode(value, validate=True)))


class MetadataCache:
    def __init__(self, path, identity):
        self.db = sqlite3.connect(path)
        try:
            self.db.execute('PRAGMA journal_mode=DELETE')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('CREATE TABLE IF NOT EXISTS identity (value TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS records '
                            '(node TEXT, kind TEXT, payload BLOB NOT NULL, sha256 TEXT NOT NULL, '
                            'PRIMARY KEY(node, kind))')
            expected = json.dumps({'cache_schema': 1, 'export': identity}, sort_keys=True)
            row = self.db.execute('SELECT value FROM identity').fetchone()
            if row is not None and row[0] != expected:
                raise ValueError('Metadata cache belongs to a different export; refusing unsafe reuse')
            if row is None:
                self.db.execute('INSERT INTO identity VALUES (?)', (expected,))
            self.db.commit()
        except Exception:
            self.db.close()
            raise

    def get(self, node, kind):
        row = self.db.execute('SELECT payload,sha256 FROM records WHERE node=? AND kind=?', (node, kind)).fetchone()
        if row is None:
            return None
        payload, checksum = row
        if hashlib.sha256(payload).hexdigest() != checksum:
            raise ValueError(f'Metadata cache checksum mismatch for {node} ({kind})')
        data = json.loads(payload)
        if kind == 'attributes':
            return {int(attr): unpack(ua.DataValue, value) for attr, value in data.items()}
        return [unpack(ua.ReferenceDescription, value) for value in data]

    def put_many(self, kind, records):
        self.put_bundle((node, kind, values) for node, values in records)

    def put_bundle(self, records):
        """Commit all record kinds for a capture batch in one transaction."""
        rows = []
        for node, kind, values in records:
            data = ({str(attr): pack(value) for attr, value in values.items()}
                    if kind == 'attributes' else [pack(value) for value in values])
            payload = json.dumps(data, separators=(',', ':')).encode('utf-8')
            rows.append((node, kind, payload, hashlib.sha256(payload).hexdigest()))
        with self.db:
            self.db.executemany('INSERT OR REPLACE INTO records VALUES (?,?,?,?)', rows)

    def close(self):
        self.db.close()
