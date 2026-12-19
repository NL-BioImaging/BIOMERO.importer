"""Startup recovery: which orders are failed and which are resumed (#88)."""
from datetime import datetime, timedelta, timezone

import pytest

from biomero_importer.utils.ingest_tracker import (
    STAGE_IMPORTED, STAGE_INGEST_FAILED, STAGE_INGEST_STARTED,
    STAGE_NEW_ORDER, STAGE_PREPROCESSING, IngestionTracking,
    get_ingest_tracker, initialize_ingest_tracker)
from biomero_importer.utils.initialize import (
    finalize_dangling_orders_and_get_last_id as finalize,
    resume_pending_max_age_hours)


@pytest.fixture
def tracker(tmp_path):
    cfg = {'ingest_tracking_db': f"sqlite:///{tmp_path / 't.db'}",
           'log_file_path': str(tmp_path / 't.log')}
    assert initialize_ingest_tracker(cfg)
    t = get_ingest_tracker()
    yield t
    t.dispose()


def add(tracker, uuid, stage, age_hours=None):
    """Add a row; without age_hours the database sets the timestamp."""
    stamp = (datetime.now(timezone.utc) - timedelta(hours=age_hours)
             if age_hours is not None else None)
    with tracker.Session() as s:
        row = IngestionTracking(
            uuid=uuid, stage=stage, group_name='g', user_name='u',
            destination_id='1', destination_type='Dataset', _files='[]',
            **({'timestamp': stamp} if stamp else {}))
        s.add(row)
        s.commit()
        return row.id


def rows(tracker, uuid):
    with tracker.Session() as s:
        return [(r.stage, r.description) for r in s.query(IngestionTracking)
                .filter_by(uuid=uuid).order_by(IngestionTracking.id)]


def test_queued_order_is_resumed(tracker):
    pid = add(tracker, 'a', STAGE_NEW_ORDER)
    assert finalize(tracker, IngestionTracking, days=10) == pid - 1
    assert rows(tracker, 'a') == [(STAGE_NEW_ORDER, None)]


@pytest.mark.parametrize('stage', [STAGE_INGEST_STARTED, STAGE_PREPROCESSING])
def test_started_order_is_failed_with_reason(tracker, stage):
    add(tracker, 'a', STAGE_NEW_ORDER)
    last = add(tracker, 'a', stage)
    assert finalize(tracker, IngestionTracking, days=10) == last + 1
    stages = rows(tracker, 'a')
    assert stages[-1][0] == STAGE_INGEST_FAILED
    assert 'stopped before' in stages[-1][1]


def test_finished_orders_are_untouched(tracker):
    for uuid, end in (('a', STAGE_IMPORTED), ('b', STAGE_INGEST_FAILED)):
        add(tracker, uuid, STAGE_NEW_ORDER)
        add(tracker, uuid, STAGE_INGEST_STARTED)
        add(tracker, uuid, end)
    finalize(tracker, IngestionTracking, days=10)
    assert len(rows(tracker, 'a')) == len(rows(tracker, 'b')) == 3


def test_stale_queued_order_is_failed_not_resumed(tracker):
    add(tracker, 'old', STAGE_NEW_ORDER, age_hours=30)
    new_id = add(tracker, 'new', STAGE_NEW_ORDER)
    assert finalize(tracker, IngestionTracking, days=10,
                    resume_max_age_hours=24) == new_id - 1
    stage, text = rows(tracker, 'old')[-1]
    assert stage == STAGE_INGEST_FAILED
    assert 'waited longer than 24 hours' in text and 'again' in text
    assert rows(tracker, 'new') == [(STAGE_NEW_ORDER, None)]


def test_mixed_history_resumes_only_never_started(tracker):
    add(tracker, 'done', STAGE_NEW_ORDER)
    add(tracker, 'done', STAGE_IMPORTED)
    add(tracker, 'cut', STAGE_NEW_ORDER)
    add(tracker, 'cut', STAGE_INGEST_STARTED)
    q1 = add(tracker, 'q1', STAGE_NEW_ORDER)
    q2 = add(tracker, 'q2', STAGE_NEW_ORDER)
    mark = finalize(tracker, IngestionTracking, days=10)
    assert mark == q1 - 1
    assert rows(tracker, 'cut')[-1][0] == STAGE_INGEST_FAILED
    with tracker.Session() as s:
        ids = [r.id for r in s.query(IngestionTracking).filter(
            IngestionTracking.stage == STAGE_NEW_ORDER,
            IngestionTracking.id > mark)]
    assert ids == [q1, q2]


def test_order_older_than_lookback_is_left_alone(tracker):
    old = add(tracker, 'old', STAGE_NEW_ORDER, age_hours=24 * 11)
    assert finalize(tracker, IngestionTracking, days=10) == old
    assert rows(tracker, 'old') == [(STAGE_NEW_ORDER, None)]


def test_setting_reads_env_then_config_then_default(monkeypatch):
    monkeypatch.delenv('RESUME_PENDING_MAX_AGE_HOURS', raising=False)
    assert resume_pending_max_age_hours({}) == 24
    assert resume_pending_max_age_hours(
        {'resume_pending_max_age_hours': 6}) == 6
    monkeypatch.setenv('RESUME_PENDING_MAX_AGE_HOURS', '2.5')
    assert resume_pending_max_age_hours(
        {'resume_pending_max_age_hours': 6}) == 2.5
    monkeypatch.setenv('RESUME_PENDING_MAX_AGE_HOURS', 'soon')
    assert resume_pending_max_age_hours({}) == 24
    monkeypatch.setenv('RESUME_PENDING_MAX_AGE_HOURS', 'inf')
    assert resume_pending_max_age_hours({}) == 24
