# initialize.py

import yaml
import json
import logging
import os
import time
from pathlib import Path
from .ingest_tracker import initialize_ingest_tracker
from sqlalchemy.sql import func
from datetime import datetime, timedelta, timezone
from sqlalchemy import func
from .ingest_tracker import (
    STAGE_NEW_ORDER,
    STAGE_INGEST_FAILED,
    STAGE_IMPORTED,
    STAGE_INGEST_STARTED,
    STAGE_PREPROCESSING
)

ENV_RESUME_MAX_AGE = "RESUME_PENDING_MAX_AGE_HOURS"
DEFAULT_RESUME_MAX_AGE_HOURS = 24.0


def resume_pending_max_age_hours(config: dict) -> float:
    """Hours a queued order may wait and still be resumed after a restart.

    The ``RESUME_PENDING_MAX_AGE_HOURS`` environment variable overrides
    ``resume_pending_max_age_hours`` in the config file; the default is 24.
    An invalid value logs a warning and keeps the default.
    """
    raw = os.getenv(ENV_RESUME_MAX_AGE) or config.get(
        "resume_pending_max_age_hours")
    if raw is None:
        return DEFAULT_RESUME_MAX_AGE_HOURS
    try:
        hours = float(raw)
        if 0 <= hours <= 24 * 365:
            return hours
    except (TypeError, ValueError):
        pass
    logging.getLogger(__name__).warning(
        "Invalid resume_pending_max_age_hours %r; using %s",
        raw, DEFAULT_RESUME_MAX_AGE_HOURS)
    return DEFAULT_RESUME_MAX_AGE_HOURS


def load_settings(file_path: str) -> dict:
    """
    Load settings from either a YAML or JSON file.
    """
    logger = logging.getLogger(__name__)
    try:
        file_path_obj = Path(file_path)
        if not file_path_obj.exists():
            logger.error(f"Settings file not found: {file_path_obj}")
            raise FileNotFoundError(
                f"Settings file not found: {file_path_obj}")

        logger.debug(f"Loading settings from {file_path_obj}")
        with file_path_obj.open('r') as file:
            if file_path_obj.suffix in ['.yml', '.yaml']:
                settings = yaml.safe_load(file)
                logger.debug("Successfully loaded YAML settings")
                return settings
            elif file_path_obj.suffix == '.json':
                settings = json.load(file)
                logger.debug("Successfully loaded JSON settings")
                return settings
            else:
                logger.error(f"Unsupported file format: {file_path_obj}")
                raise ValueError(f"Unsupported file format: {file_path_obj}")
    except Exception as e:
        logger.error(f"Failed to load settings from {file_path_obj}: {str(e)}")
        raise


def initialize_system(config: dict) -> None:
    """
    Performs initial system setup.
    In the updated database-driven mode, group checks are no longer performed.
    Waits for database to be ready before proceeding.
    """
    logger = logging.getLogger(__name__)
    try:
        logger.info("Starting system initialization (database-driven mode)...")
        logger.debug("Initializing ingest tracking database...")
        
        # Wait for database to be ready with retry logic
        max_retries = 20  # ~3.5 minutes with exponential backoff
        for attempt in range(max_retries):
            success = initialize_ingest_tracker(config)
            if success:
                logger.info("System initialization completed successfully.")
                return
            else:
                if attempt == 0:
                    logger.info("Database not ready yet, waiting...")
                elif attempt % 5 == 0:  # Log every few attempts
                    logger.info("Still waiting for database (attempt %d/%d)...", attempt + 1, max_retries)
                
                if attempt < max_retries - 1:
                    wait_time = min(5 * (1.5 ** attempt), 30)  # Exponential backoff, max 30s
                    time.sleep(wait_time)
        
        logger.error("Failed to initialize database after %d attempts", max_retries)
        raise Exception("Database initialization failed after maximum retries")
        
    except Exception as e:
        logger.error(f"System initialization failed: {str(e)}", exc_info=True)
        raise


def finalize_dangling_orders_and_get_last_id(
        ingest_tracker, IngestionTracking, days=1, resume_max_age_hours=24.0):
    """
    Fail the orders a previous run interrupted and return the poller watermark.

    Looks at orders logged as STAGE_NEW_ORDER within the last `days` days that
    have no completion entry (STAGE_IMPORTED or STAGE_INGEST_FAILED):

      * Orders that had started (a STAGE_INGEST_STARTED or STAGE_PREPROCESSING
        entry) were interrupted: a STAGE_INGEST_FAILED entry with the reason
        is appended.
      * Never-started orders queued longer than `resume_max_age_hours` are
        failed likewise, telling the user to submit again.
      * Younger never-started orders are left alone and resumed: the returned
        watermark is the id of the oldest one minus 1, so the poller picks
        them up. The poller starts orders in id order, so every pending entry
        above that id was never started either.

    Existing records are never edited; entries are only appended.

    :return: The watermark: the id before the oldest resumed order, else the
        highest id in the table (0 if empty).
    """
    # Timestamps are written by the database (UTC / timestamptz), so compare
    # against an aware UTC time, not the container's local time.
    now = datetime.now(timezone.utc)
    cutoff_time = now - timedelta(days=days)
    fresh_time = now - timedelta(hours=resume_max_age_hours)
    Session = ingest_tracker.Session
    logger = logging.getLogger(__name__)
    with Session() as session:
        processed = session.query(IngestionTracking.uuid).filter(
            IngestionTracking.stage.in_([STAGE_IMPORTED, STAGE_INGEST_FAILED])
        ).distinct().subquery()
        started = {u for (u,) in session.query(IngestionTracking.uuid).filter(
            IngestionTracking.stage.in_(
                [STAGE_INGEST_STARTED, STAGE_PREPROCESSING]),
            IngestionTracking.timestamp >= cutoff_time)}
        dangling = session.query(IngestionTracking).filter(
            IngestionTracking.stage == STAGE_NEW_ORDER,
            IngestionTracking.timestamp >= cutoff_time,
            ~IngestionTracking.uuid.in_(processed)
        ).order_by(IngestionTracking.id.asc()).all()
        fresh_ids = {i for (i,) in session.query(IngestionTracking.id).filter(
            IngestionTracking.stage == STAGE_NEW_ORDER,
            IngestionTracking.timestamp >= fresh_time)}

        resumed_ids = []
        failed = 0
        seen = set()
        for order in dangling:
            if order.uuid in seen:
                continue
            seen.add(order.uuid)
            if order.uuid in started:
                reason = ("The importer stopped before this import finished. "
                          "Submit the order again.")
            elif order.id in fresh_ids:
                resumed_ids.append(order.id)
                continue
            else:
                reason = (f"The order waited longer than "
                          f"{resume_max_age_hours:g} hours in the queue while "
                          "the importer was not running. Submit it again.")
            session.add(IngestionTracking(
                uuid=order.uuid,
                stage=STAGE_INGEST_FAILED,
                group_name=order.group_name,
                user_name=order.user_name,
                destination_id=order.destination_id,
                destination_type=order.destination_type,
                files=order.files,
                file_names=order.file_names,
                import_options=order.import_options,
                description=reason,
            ))
            failed += 1
        logger.info("Startup recovery: %d interrupted or expired order(s) "
                    "failed, %d queued order(s) resumed",
                    failed, len(resumed_ids))

        if resumed_ids:
            last_max_id = min(resumed_ids) - 1
        else:
            last_max_id = session.query(func.max(IngestionTracking.id)).scalar()
        session.commit()
        return last_max_id if last_max_id is not None else 0


def test_omero_connection():
    import os
    import time
    from omero.gateway import BlitzGateway
    logger = logging.getLogger(__name__)
    host = os.getenv("OMERO_HOST")
    user = os.getenv("OMERO_USER")
    password = os.getenv("OMERO_PASSWORD")
    port = os.getenv("OMERO_PORT")
    
    max_retries = 30  # 5 minutes with 10-second intervals
    retry_delay = 10
    
    for attempt in range(max_retries):
        try:
            conn = BlitzGateway(user, password, host=host, port=port, secure=True)
            if conn.connect():
                logger.info("Successfully connected to OMERO server at %s:%s", host, port)
                conn.close()
                return True
            else:
                if attempt == 0:
                    logger.info("Waiting for OMERO server to become ready at %s:%s...", host, port)
                elif attempt % 6 == 0:  # Log every minute
                    logger.info("Still waiting for OMERO server (attempt %d/%d)...", attempt + 1, max_retries)
        except Exception as e:
            # Handle common OMERO startup issues
            error_msg = str(e).lower()
            if any(phrase in error_msg for phrase in [
                'server not fully initialized',
                'obtained null object prox',
                'connection refused',
                'could not connect',
                'apiusageexception',
                'name or service not known'
            ]):
                if attempt == 0:
                    logger.info("OMERO server not ready yet, waiting...")
                elif attempt % 6 == 0:  # Log every minute
                    logger.info("Still waiting for OMERO server (attempt %d/%d)...", attempt + 1, max_retries)
            else:
                logger.error("Unexpected error during OMERO connection test: %s", e, exc_info=True)
                return False
        
        if attempt < max_retries - 1:
            time.sleep(retry_delay)
    
    logger.error("Failed to connect to OMERO server after %d attempts (%d minutes)", max_retries, (max_retries * retry_delay) // 60)
    return False
