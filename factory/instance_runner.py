"""
Instance Runner: Executes an individual isolated TikTok Telegram Bot instance.
Run via: python -m factory.instance_runner --bot-id <bot_id>
"""
import sys
import os
import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Add project root to sys.path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dns_accelerator
from factory.config import decrypt_token, LOGS_DIR
from factory.database_manager import sync_get_bot, sync_update_bot_status
from factory.token_manager import clear_bot_webhook


def setup_instance_logger(bot_id: int, log_file: Path):
    """Setup dedicated logger for this bot instance."""
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    fmt = logging.Formatter(f"[BOT-{bot_id}] %(asctime)s - %(levelname)s - %(message)s")

    # Console handler
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    # Dedicated rotating file handler
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        rf = RotatingFileHandler(log_file, maxBytes=3 * 1024 * 1024, backupCount=2, encoding="utf-8")
        rf.setFormatter(fmt)
        logger.addHandler(rf)
    except Exception as e:
        sys.stderr.write(f"Failed to setup rotating file handler: {e}\n")


def main():
    parser = argparse.ArgumentParser(description="TokSpy Bot Instance Runner")
    parser.add_argument("--bot-id", type=int, required=True, help="Telegram Bot ID")
    args = parser.parse_args()

    bot_id = args.bot_id
    log_file = LOGS_DIR / f"bot_{bot_id}.log"
    setup_instance_logger(bot_id, log_file)
    log = logging.getLogger(f"instance_{bot_id}")

    log.info("Starting bot runner for Bot ID %s (PID: %s)...", bot_id, os.getpid())

    # 1. Fetch metadata from DB
    bot_record = sync_get_bot(bot_id)
    if not bot_record:
        log.critical("Bot ID %s not found in factory database!", bot_id)
        sys.exit(1)

    enc_token = bot_record.get("encrypted_token")
    db_name = bot_record.get("db_name", f"tokspy_bot_{bot_id}")

    # 2. Decrypt token
    try:
        token = decrypt_token(enc_token)
    except Exception as e:
        err_msg = f"Failed to decrypt token: {e}"
        log.critical(err_msg)
        sync_update_bot_status(bot_id, "error", pid=None, error_message=err_msg)
        sys.exit(1)

    if not token or ":" not in token:
        err_msg = "Decrypted token is invalid or empty"
        log.critical(err_msg)
        sync_update_bot_status(bot_id, "error", pid=None, error_message=err_msg)
        sys.exit(1)

    # 3. Clean up any active webhook so long-polling works smoothly
    try:
        asyncio.run(clear_bot_webhook(token))
        log.info("Verified webhook is cleared for Bot ID %s", bot_id)
    except Exception as e:
        log.warning("Webhook cleanup warning: %s", e)

    # 4. Set environment variables for this process
    os.environ["BOT_TOKEN"] = token
    os.environ["DB_NAME"] = db_name
    os.environ["INSTANCE_LOG_FILE"] = str(log_file)

    # 5. Mark status as running with PID in database
    sync_update_bot_status(bot_id, "running", pid=os.getpid())
    log.info("Instance registered in DB as 'running' with PID %s, DB: %s", os.getpid(), db_name)

    # 6. Import bot module and launch main
    try:
        import bot
        bot.main(token=token, db_name=db_name)
    except KeyboardInterrupt:
        log.info("Received interrupt signal. Stopping bot gracefully...")
        sync_update_bot_status(bot_id, "stopped", pid=None)
        sys.exit(0)
    except SystemExit as se:
        log.info("Process received SystemExit (%s)", se)
        sync_update_bot_status(bot_id, "stopped", pid=None)
        sys.exit(se.code if isinstance(se.code, int) else 0)
    except Exception as e:
        err_msg = f"Runtime crash: {e}"
        log.critical(err_msg, exc_info=True)
        sync_update_bot_status(bot_id, "error", pid=None, error_message=err_msg)
        sys.exit(1)


if __name__ == "__main__":
    main()
