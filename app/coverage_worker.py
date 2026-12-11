import logging
import os
import time

import psycopg

from email_delivery import deliver_pending_notifications
from foreman_coverage import ensure_foreman_schema, refresh_confirmation_windows


POLL_INTERVAL_SECONDS = 30


def main() -> None:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL must be set for the coverage worker.")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logger = logging.getLogger("coverage-worker")
    ensure_foreman_schema(database_url)
    logger.info("Foreman coverage notification worker started; automatic offers are disabled.")

    while True:
        try:
            refresh_confirmation_windows(database_url)
        except (psycopg.Error, ValueError):
            logger.exception("Could not advance foreman confirmation windows.")
        try:
            emailed = deliver_pending_notifications(database_url)
        except psycopg.Error:
            logger.exception("Could not deliver coverage emails.")
        else:
            if emailed:
                logger.info("Emailed %s coverage notification(s).", emailed)
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
