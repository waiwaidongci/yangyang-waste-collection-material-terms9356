"""Adjudicate competing rules inside a handoff and keep immutable receipts.

A handoff may carry several source packets at once. Rules that describe the same
material subject (normalised phrase plus district) compete with each other; only
the strictest rule is admitted to the live index. Every competition appends an
immutable adjudication receipt so a losing draft can still be read in its
original wording and the counter staff can see exactly when it was settled and
whether residents must refresh their guidance.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import journal, postings, semantics, withdrawals

WITHDRAWN_WINNER = ''


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS handoff_group(
        handoff TEXT PRIMARY KEY, version INTEGER NOT NULL UNIQUE
            REFERENCES activation_event(version),
        packet_count INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS packet_admission(
        handoff TEXT NOT NULL REFERENCES handoff_group(handoff),
        position INTEGER NOT NULL,
        packet TEXT NOT NULL REFERENCES intake(packet),
        status TEXT NOT NULL CHECK(status IN ('admitted','rejected_adjudication')),
        PRIMARY KEY(handoff,packet)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS rule_subject(
        version INTEGER NOT NULL, record TEXT NOT NULL,
        subject_phrase TEXT NOT NULL, subject_region TEXT NOT NULL,
        phrase_tokens TEXT NOT NULL,
        PRIMARY KEY(version,record),
        FOREIGN KEY(version,record) REFERENCES published_record(version,record) ON DELETE CASCADE
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS rule_subject_lookup '
               'ON rule_subject(version,subject_phrase,subject_region)')
    db.execute('''CREATE TABLE IF NOT EXISTS adjudication_event(
        sequence INTEGER PRIMARY KEY, handoff TEXT NOT NULL,
        version INTEGER NOT NULL REFERENCES activation_event(version),
        subject_phrase TEXT NOT NULL, subject_region TEXT NOT NULL,
        winner_record TEXT NOT NULL, winner_packet TEXT NOT NULL,
        loser_record TEXT NOT NULL, loser_packet TEXT NOT NULL,
        basis TEXT NOT NULL CHECK(basis IN (
            'stricter_conditions','reject_over_accept','equal_strictness_kept_current',
            'same_record_revision','withdrawn')),
        loser_payload TEXT NOT NULL, resident_refresh INTEGER NOT NULL,
        decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS adjudication_by_handoff ON adjudication_event(handoff,sequence)')
    db.execute('CREATE INDEX IF NOT EXISTS adjudication_by_packet ON adjudication_event(loser_packet,sequence)')
    db.execute('CREATE INDEX IF NOT EXISTS adjudication_by_subject '
               'ON adjudication_event(subject_phrase,subject_region,sequence)')


def strictness(row):
    """Ordering of how demanding a rule is; larger tuples are stricter."""
    return (len(row['phrase']), 1 if row['region'] != 'all' else 0,
            len(row['requires']) + len(row['forbids']), 1 if row['decision'] == 'reject' else 0)


def incumbent_subject(db, version, phrase_text, region):
    """Return the admitted rules already competing for one subject."""
    rows = db.execute('''SELECT s.record, p.packet, p.payload FROM rule_subject AS s
        JOIN published_record AS p ON p.version=s.version AND p.record=s.record
        WHERE s.version=? AND s.subject_phrase=? AND s.subject_region=?''',
                      (version, phrase_text, region)).fetchall()
    return [(row['record'], row['packet'], json.loads(row['payload'])) for row in rows]


def choose_basis(challenger, incumbent):
    if strictness(challenger) == strictness(incumbent):
        return 'equal_strictness_kept_current'
    if challenger['decision'] != incumbent['decision']:
        return 'reject_over_accept'
    return 'stricter_conditions'


def subject_at(db, version, phrase_text, region, tokens, watermark):
    """Evaluate the resident-facing answer for one subject at a fixed version."""
    value = {'phrase': tokens, 'region': region,
             'observed': set(semantics.attributes([], 'conditions'))}
    seen = postings.retrieve(db, version, semantics.terms(value))
    visible, held = withdrawals.overlay(seen, withdrawals.active(db, watermark))
    result = semantics.evaluate(visible, value)
    return {'outcome': result['outcome'], 'match_ids': result['match_ids']}


def admit_record(db, version, record_id, packet_id, payload):
    challenger = json.loads(payload)
    terms = sorted(semantics.keys(challenger))
    if not terms or len(terms) > 120 or any(len(term) > 160 for term in terms):
        raise ServiceError(422, 'index_keys_invalid', 'Accepted evidence cannot fit the posting policy')
    db.execute('INSERT INTO published_record VALUES(?,?,?,?,?)',
               (version, record_id, packet_id, version, payload))
    db.executemany('INSERT INTO term_posting VALUES(?,?,?)',
                   [(version, term, record_id) for term in terms])
    db.execute('INSERT INTO rule_subject VALUES(?,?,?,?,?)',
               (version, record_id, ' '.join(challenger['phrase']),
                challenger['region'], encode(list(challenger['phrase']))))
    return challenger


def retire_record(db, version, record_id):
    """Remove an admitted rule and every index row that points at it."""
    db.execute('DELETE FROM term_posting WHERE version=? AND record=?', (version, record_id))
    db.execute('DELETE FROM rule_subject WHERE version=? AND record=?', (version, record_id))
    db.execute('DELETE FROM published_record WHERE version=? AND record=?', (version, record_id))


def materialize(db, version, previous, packet, restored):
    """Clone the prior index, then adjudicate every packet in the handoff."""
    source_version = previous if restored is None else restored
    postings.clone(db, version, source_version)
    db.execute('INSERT INTO rule_subject SELECT ?,record,subject_phrase,subject_region,phrase_tokens '
               'FROM rule_subject WHERE version=?', (version, source_version))
    empty_changes = {key: 0 for key in ('inserted', 'updated', 'withdrawn', 'unchanged')}
    if restored is not None:
        return {'record_count': db.execute(
            'SELECT count(*) FROM published_record WHERE version=?', (version,)).fetchone()[0],
            'changes': empty_changes, 'adjudications': 0, 'handoff': None,
            'resident_refresh': False, 'refresh_subjects': [], 'packets': []}

    group = db.execute('SELECT handoff,packet_count FROM handoff_group WHERE version=?',
                       (version,)).fetchone()
    if group is None:  # Defensive: publish() always opens the handoff first.
        raise ServiceError(500, 'handoff_missing', 'Publication handoff was not opened')
    handoff_id = group['handoff']
    packet_ids = [row['packet'] for row in db.execute(
        'SELECT packet FROM packet_admission WHERE handoff=? ORDER BY position', (handoff_id,))]

    # A record identifier may only appear once per handoff; otherwise the winner
    # would depend on packet ordering and the receipt could not name one loser.
    placeholders = ','.join('?' for _ in packet_ids)
    duplicate = db.execute(
        f'SELECT record FROM packet_mutation WHERE packet IN ({placeholders}) '
        'GROUP BY record HAVING COUNT(*) > 1', packet_ids).fetchone()
    if duplicate is not None:
        raise ServiceError(409, 'duplicate_record_in_handoff',
                           f"Record {duplicate['record']} appears in more than one handoff packet")

    changes = dict(empty_changes)
    # receipt: (winner_id, winner_packet, loser_id, loser_packet, basis, loser_body, subject, tokens)
    receipts = []
    affected = {}
    for packet_id in packet_ids:
        entries = db.execute(
            'SELECT record,operation,payload FROM packet_mutation WHERE packet=? ORDER BY position',
            (packet_id,)).fetchall()
        packet_lost = False
        for entry in entries:
            record_id, operation, payload = entry['record'], entry['operation'], entry['payload']
            present = db.execute(
                'SELECT payload FROM published_record WHERE version=? AND record=?',
                (version, record_id)).fetchone()
            if operation == 'withdraw':
                if present is None:
                    raise ServiceError(409, 'unknown_withdrawal',
                                       f'Record {record_id} is outside the active index')
                old = json.loads(present['payload'])
                subject = (' '.join(old['phrase']), old['region'])
                affected[subject] = list(old['phrase'])
                retire_record(db, version, record_id)
                changes['withdrawn'] += 1
                receipts.append((WITHDRAWN_WINNER, '', record_id, packet_id, 'withdrawn',
                                 old, subject, list(old['phrase'])))
                continue

            challenger = json.loads(payload)
            phrase_text = ' '.join(challenger['phrase'])
            subject = (phrase_text, challenger['region'])
            rivals = incumbent_subject(db, version, phrase_text, challenger['region'])
            same_record = next((item for item in rivals if item[0] == record_id), None)
            if same_record is not None:
                incumbent_id, incumbent_packet, incumbent = same_record
                if present is not None and present['payload'] == payload:
                    changes['unchanged'] += 1
                    continue
                winner_id, winner_packet = record_id, packet_id
                loser_id, loser_packet, loser_body = incumbent_id, incumbent_packet, incumbent
                basis = 'same_record_revision'
            elif present is not None:
                # Same record id moving to a new material subject: retire the old
                # subject row before admitting the revision, otherwise it lingers.
                incumbent = json.loads(present['payload'])
                old_subject = (' '.join(incumbent['phrase']), incumbent['region'])
                affected[old_subject] = list(incumbent['phrase'])
                retire_record(db, version, record_id)
                present = None
                rivals = incumbent_subject(db, version, phrase_text, challenger['region'])
                if rivals:
                    incumbent_id, incumbent_packet, incumbent = rivals[0]
                    basis = choose_basis(challenger, incumbent)
                    if strictness(challenger) <= strictness(incumbent):
                        packet_lost = True
                        receipts.append((incumbent_id, incumbent_packet, record_id, packet_id,
                                         basis, challenger, subject, list(challenger['phrase'])))
                        affected[subject] = list(challenger['phrase'])
                        continue
                    winner_id, winner_packet = record_id, packet_id
                    loser_id, loser_packet, loser_body = incumbent_id, incumbent_packet, incumbent
                else:
                    winner_id = winner_packet = loser_id = loser_packet = loser_body = basis = None
            elif rivals:
                incumbent_id, incumbent_packet, incumbent = rivals[0]
                basis = choose_basis(challenger, incumbent)
                if strictness(challenger) <= strictness(incumbent):
                    # The later, equally-or-less strict draft loses; the current rule stays.
                    packet_lost = True
                    receipts.append((incumbent_id, incumbent_packet, record_id, packet_id,
                                     basis, challenger, subject, list(challenger['phrase'])))
                    affected[subject] = list(challenger['phrase'])
                    continue
                winner_id, winner_packet = record_id, packet_id
                loser_id, loser_packet, loser_body = incumbent_id, incumbent_packet, incumbent
            else:
                winner_id = winner_packet = loser_id = loser_packet = loser_body = basis = None

            if loser_body is not None:
                retire_record(db, version, loser_id)
                receipts.append((winner_id, winner_packet, loser_id, loser_packet, basis,
                                 loser_body, subject, list(challenger['phrase'])))
                affected[subject] = list(challenger['phrase'])

            status = 'updated' if present else 'inserted'
            admit_record(db, version, record_id, packet_id, payload)
            changes[status] += 1

        db.execute('UPDATE packet_admission SET status=? WHERE handoff=? AND packet=?',
                   ('rejected_adjudication' if packet_lost else 'admitted', handoff_id, packet_id))

    if changes['unchanged'] and sum(changes.values()) == changes['unchanged'] and not receipts:
        raise ServiceError(409, 'no_effect', 'This packet would not change the published index')
    count = db.execute('SELECT count(*) FROM published_record WHERE version=?', (version,)).fetchone()[0]
    if count > 4000:
        raise ServiceError(422, 'index_capacity', 'Split the source scope before publishing')

    watermark = withdrawals.sequence(db)
    refresh_cache = {}
    for (phrase_text, region), tokens in affected.items():
        before = subject_at(db, previous, phrase_text, region, tokens, watermark)
        after = subject_at(db, version, phrase_text, region, tokens, watermark)
        refresh_cache[(phrase_text, region)] = before != after

    refresh_subjects = []
    for (winner_id, winner_packet, loser_id, loser_packet, basis,
         loser_body, subject, tokens) in receipts:
        phrase_text, region = subject
        refreshed = refresh_cache[subject]
        if refreshed:
            refresh_subjects.append({'subject_phrase': phrase_text, 'subject_region': region})
        db.execute('''INSERT INTO adjudication_event(
            handoff,version,subject_phrase,subject_region,winner_record,winner_packet,
            loser_record,loser_packet,basis,loser_payload,resident_refresh)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                   (handoff_id, version, phrase_text, region, winner_id, winner_packet,
                    loser_id, loser_packet, basis, encode(loser_body), 1 if refreshed else 0))

    return {'record_count': count, 'changes': changes, 'adjudications': len(receipts),
            'handoff': handoff_id, 'resident_refresh': bool(refresh_subjects),
            'refresh_subjects': refresh_subjects, 'packets': packet_ids,
            'admissions': [dict(row) for row in db.execute(
                'SELECT position,packet,status FROM packet_admission WHERE handoff=? ORDER BY position',
                (handoff_id,))]}


def open_handoff(db, handoff_id, packet_ids, version):
    db.execute('INSERT INTO handoff_group(handoff,version,packet_count) VALUES(?,?,?)',
               (handoff_id, version, len(packet_ids)))
    db.executemany('INSERT INTO packet_admission(handoff,position,packet,status) VALUES(?,?,?,?)',
                   [(handoff_id, position, packet_id, 'admitted')
                    for position, packet_id in enumerate(packet_ids, 1)])


def existing_handoff(db, handoff_id):
    group = db.execute('SELECT * FROM handoff_group WHERE handoff=?', (handoff_id,)).fetchone()
    if group is None:
        return None
    version = group['version']
    admissions = [dict(row) for row in db.execute(
        'SELECT position,packet,status FROM packet_admission WHERE handoff=? ORDER BY position',
        (handoff_id,))]
    receipts = [receipt_view(row) for row in db.execute(
        'SELECT * FROM adjudication_event WHERE handoff=? ORDER BY sequence', (handoff_id,))]
    parent = db.execute('SELECT parent FROM activation_event WHERE version=?', (version,)).fetchone()['parent']
    return {'version': version, 'previous_version': parent, 'handoff': handoff_id,
            'packets': [item['packet'] for item in admissions], 'admissions': admissions,
            'adjudications': receipts, 'adjudication_count': len(receipts),
            'resident_refresh': any(item['resident_refresh'] for item in receipts),
            'replayed_handoff': True}


def receipt_view(row):
    return {'sequence': row['sequence'], 'handoff': row['handoff'], 'version': row['version'],
            'subject_phrase': row['subject_phrase'], 'subject_region': row['subject_region'],
            'winner_record': row['winner_record'], 'winner_packet': row['winner_packet'],
            'loser_record': row['loser_record'], 'loser_packet': row['loser_packet'],
            'basis': row['basis'], 'loser_payload': json.loads(row['loser_payload']),
            'resident_refresh': bool(row['resident_refresh']), 'decided_at': row['decided_at']}


def list_adjudications(db, data):
    after = journal.integer(data.get('after_sequence', 0), 0, journal.MAX_SEQUENCE, 'after_sequence')
    limit = journal.integer(data.get('limit', 30), 1, 100, 'limit')
    clauses, params = ['sequence>?'], [after]
    if data.get('handoff') is not None:
        clauses.append('handoff=?')
        params.append(journal.identifier(data['handoff'], 'handoff'))
    if data.get('packet') is not None:
        clauses.append('loser_packet=?')
        params.append(journal.identifier(data['packet'], 'packet'))
    if data.get('subject_phrase') is not None:
        clauses.append('subject_phrase=?')
        params.append(journal.text(data['subject_phrase'], 'subject_phrase', 120))
    if data.get('region') is not None:
        clauses.append('subject_region=?')
        params.append(journal.identifier(data['region'], 'region'))
    rows = db.execute(
        'SELECT * FROM adjudication_event WHERE ' + ' AND '.join(clauses)
        + ' ORDER BY sequence LIMIT ?', (*params, limit + 1)).fetchall()
    items = [receipt_view(row) for row in rows[:limit]]
    return {'adjudications': items,
            'next_after': rows[limit - 1]['sequence'] if len(rows) > limit else None}


def trace_packet(db, data):
    packet = journal.identifier(data.get('packet'), 'packet')
    intake = journal.get(db, packet)
    admissions = [dict(row) for row in db.execute(
        'SELECT handoff,status FROM packet_admission WHERE packet=? ORDER BY handoff', (packet,))]
    receipts = [receipt_view(row) for row in db.execute(
        'SELECT * FROM adjudication_event WHERE loser_packet=? OR winner_packet=? ORDER BY sequence',
        (packet, packet))]
    mutations = []
    for row in db.execute(
            'SELECT position,record,operation,payload FROM packet_mutation WHERE packet=? ORDER BY position',
            (packet,)):
        item = dict(row)
        item['payload'] = json.loads(item['payload']) if item['payload'] else None
        mutations.append(item)
    if any(item['status'] == 'admitted' for item in admissions):
        status = 'admitted'
    elif admissions:
        status = 'rejected_adjudication'
    else:
        status = 'never_adjudicated'
    return {**intake, 'trace_status': status, 'admissions': admissions,
            'adjudications': receipts, 'original_entries': mutations}
