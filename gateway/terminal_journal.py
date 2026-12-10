"""Local durable consumer model for the unallocated RevC terminal journal.

This module has no PLC addresses, MC client, or ACK writer. It validates mock
records and persists the PC acknowledgement transactionally in SQLite.
"""
import json
from pathlib import Path
import sqlite3

from gateway.plc.result_mailbox import MAGIC, VERSION, crc, get32

EVENT_KINDS = {1: 'VERIFIED_DONE', 2: 'DONE_CONFIRMED',
               3: 'CANCELLED', 4: 'QUARANTINED'}


class DurableTerminalConsumer:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS terminal_events(
            event_generation INTEGER NOT NULL, event_sequence INTEGER NOT NULL,
            event_kind INTEGER NOT NULL, outcome INTEGER NOT NULL, error INTEGER NOT NULL,
            epoch INTEGER NOT NULL, mailbox_sequence INTEGER NOT NULL,
            object_uid_words TEXT NOT NULL, identity_words TEXT NOT NULL,
            PRIMARY KEY(event_generation,event_sequence));
          CREATE TABLE IF NOT EXISTS durable_ack(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            event_generation INTEGER NOT NULL, event_sequence INTEGER NOT NULL);
        ''')
        self.db.commit()

    def close(self):
        self.db.close()

    @staticmethod
    def _validate(record, commit_a, commit_b):
        required = ('protocol_version', 'event_generation', 'event_sequence',
                    'event_kind', 'outcome', 'error', 'identity_words')
        if any(k not in record for k in required):
            raise ValueError('Incomplete terminal event record')
        generation, sequence = record['event_generation'], record['event_sequence']
        if (type(generation) is not int or not 0 < generation < 2**32
                or type(sequence) is not int or not 0 < sequence < 2**32
                or record['protocol_version'] != 1
                or commit_a != sequence or commit_b != sequence):
            raise ValueError('Torn/unpublished terminal event')
        if record['event_kind'] not in EVENT_KINDS:
            raise ValueError('Unknown terminal event kind')
        words = record['identity_words']
        if (not isinstance(words, list) or len(words) != 64
                or any(type(x) is not int or not 0 <= x <= 0xffff for x in words)):
            raise ValueError('Full 64-word identity required')
        if words[:2] != [MAGIC, VERSION] or crc(words[:61]) != get32(words, 61):
            raise ValueError('Mailbox identity/CRC invalid')
        if get32(words, 44) != get32(words, 4):
            raise ValueError('Repeated mailbox sequence mismatch')
        return generation, sequence, words

    def consume_mock(self, record, *, commit_a, commit_b):
        generation, sequence, words = self._validate(record, commit_a, commit_b)
        existing = self.db.execute(
            'SELECT identity_words,event_kind,outcome,error FROM terminal_events '
            'WHERE event_generation=? AND event_sequence=?', (generation, sequence)).fetchone()
        canonical = json.dumps(words, separators=(',', ':'))
        signature = (canonical, record['event_kind'], record['outcome'], record['error'])
        if existing is not None:
            if existing != signature:
                raise ValueError('Conflicting duplicate terminal event')
            return dict(status='DUPLICATE_REPLAY', event_generation=generation,
                        event_sequence=sequence, durable_ack=True)
        ack = self.db.execute('SELECT event_generation,event_sequence FROM durable_ack WHERE singleton=1').fetchone()
        if ack is None:
            if sequence != 1:
                raise ValueError('Terminal event gap: first sequence must be 1')
        elif generation == ack[0]:
            if sequence != ack[1] + 1:
                raise ValueError(f'Terminal event gap: expected {ack[1]+1}, got {sequence}')
        elif sequence != 1:
            raise ValueError('New event generation must start at sequence 1')
        with self.db:
            self.db.execute('INSERT INTO terminal_events VALUES(?,?,?,?,?,?,?,?,?)',
                (generation, sequence, record['event_kind'], record['outcome'], record['error'],
                 get32(words, 6), get32(words, 4), json.dumps(words[16:40]), canonical))
            self.db.execute('INSERT INTO durable_ack VALUES(1,?,?) '
                            'ON CONFLICT(singleton) DO UPDATE SET '
                            'event_generation=excluded.event_generation,event_sequence=excluded.event_sequence',
                            (generation, sequence))
        return dict(status='DURABLY_STORED', event_generation=generation,
                    event_sequence=sequence, event_kind=EVENT_KINDS[record['event_kind']],
                    durable_ack=True)

    def ack(self):
        row = self.db.execute('SELECT event_generation,event_sequence FROM durable_ack WHERE singleton=1').fetchone()
        return None if row is None else dict(event_generation=row[0], event_sequence=row[1])
