"""Wire publication, operator review and online evidence retrieval."""
from ..errors import ServiceError
from . import adjudications, decisions, journal, postings, semantics, withdrawals


def configure(db):
    journal.setup(db)
    postings.setup(db)
    adjudications.setup(db)
    withdrawals.setup(db)
    decisions.setup(db)


def replay_single(db, handoff, packet):
    existing = adjudications.existing_handoff(db, handoff)
    if existing is None:
        return None
    if existing['packets'] != [packet]:
        raise ServiceError(409, 'handoff_reused',
                           'Handoff identifier is already bound to different packets')
    return {'version': existing['version'], 'previous_version': existing['previous_version'],
            'packet': packet, 'restored_from': None, 'replayed_handoff': True,
            'handoff': handoff, 'packets': existing['packets'],
            'admissions': existing['admissions'], 'adjudications': existing['adjudications'],
            'adjudication_count': existing['adjudication_count'],
            'resident_refresh': existing['resident_refresh'],
            'replayed': True}


def publish(db, data):
    handoff = data.get('handoff')
    packets = data.get('packets')

    if packets is not None:
        if handoff is None:
            raise ValueError('handoff is required when publishing several packets together')
        if not isinstance(packets, list) or not 1 <= len(packets) <= 50:
            raise ValueError('packets must contain 1–50 packet identifiers')
        packet_ids = [journal.identifier(value, 'packet') for value in packets]
        if len(set(packet_ids)) != len(packet_ids):
            raise ValueError('a packet can only appear once in a handoff')
        handoff = journal.identifier(handoff, 'handoff')
        existing = adjudications.existing_handoff(db, handoff)
        if existing is not None:
            if existing['packets'] != packet_ids:
                raise ServiceError(409, 'handoff_reused',
                                   'Handoff identifier is already bound to different packets')
            return {key: value for key, value in existing.items()
                    if key != 'replayed_handoff'} | {'replayed_handoff': True}
        for packet_id in packet_ids:
            journal.ensure_staged_packet(db, packet_id)
        previous = journal.current(db)
        expected = journal.integer(data.get('expected_version'), 0, journal.MAX_SEQUENCE, 'expected_version')
        if expected != previous:
            raise ServiceError(409, 'head_changed', 'Reload the current release before writing')
        reason = journal.text(data.get('reason', 'publish handoff evidence'), 'reason')
        version = previous + 1
        db.execute('INSERT INTO activation_event(version,parent,packet,restored,reason) VALUES(?,?,?,?,?)',
                   (version, previous or None, None, None, reason))
        adjudications.open_handoff(db, handoff, packet_ids, version)
        stats = adjudications.materialize(db, version, previous, None, None)
        return {'version': version, 'previous_version': previous, 'packet': None,
                'restored_from': None, **stats}

    packet = journal.identifier(data.get('packet'), 'packet')
    if handoff is not None:
        handoff = journal.identifier(handoff, 'handoff')
        replay = replay_single(db, handoff, packet)
        if replay is not None:
            return replay

    def open_group(conn, version):
        group = handoff or f'single-{packet}-v{version}'
        adjudications.open_handoff(conn, group, [packet], version)

    result = journal.activate(db, data, adjudications.materialize, open_group=open_group)
    if handoff is not None:
        result['handoff'] = handoff
        result['replayed_handoff'] = False
    return result


def restore(db, data):
    return journal.activate(db, data, adjudications.materialize, restore=True)


ACTIONS = {
    'stage-collection-vocabulary': journal.stage,
    'publish-collection-vocabulary': publish,
    'restore-collection-vocabulary': restore,
    'find-disposal-container': decisions.live_search,
    'capture-disposal-question': decisions.capture,
    'compare-collection-districts': semantics.cross_district,
    'preview-material-evidence': semantics.counter_examples,
    'show-source-rejections': journal.rejection_report,
    'publication-history': journal.history,
    'browse-publication': postings.records,
    'compare-publications': postings.difference,
    'list-search-keys': postings.key_inventory,
    'flag-evidence': withdrawals.flag,
    'clear-evidence': withdrawals.clear,
    'list-withdrawals': withdrawals.changes,
    'replay-observation': decisions.replay,
    'review-observation': decisions.review,
    'observation-timeline': decisions.timeline,
    'observation-review-queue': decisions.review_queue,
    'preview-withdrawal-impact': withdrawals.impact,
    'explain-retrieval': postings.explain_retrieval,
    'list-adjudications': adjudications.list_adjudications,
    'trace-source-packet': adjudications.trace_packet,
}

REPLAY_ACTIONS = set()
