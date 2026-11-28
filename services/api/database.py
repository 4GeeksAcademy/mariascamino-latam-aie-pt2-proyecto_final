# database.py
from pathlib import Path

from tinydb import TinyDB

DB_PATH = Path(__file__).parent / "db.json"

db = TinyDB(DB_PATH)
suppliers_table = db.table("suppliers")
dlq_table = db.table("dead_letter_queue")  # failed Celery tasks after max_retries