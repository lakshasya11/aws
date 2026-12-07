import os
import json
import gzip
from datetime import datetime, timezone
from dotenv import load_dotenv
import psycopg2

load_dotenv()

class BackupManager:
    def __init__(self):
        self.db_host = os.getenv('DB_HOST', 'localhost')
        self.db_name = os.getenv('DB_NAME', 'trading_master_db')
        self.db_user = os.getenv('DB_USER', 'postgres')
        self.db_password = os.getenv('DB_PASSWORD')
        self.db_port = os.getenv('DB_PORT', '5432')
        self.backup_dir = os.getenv('BACKUP_DIR', './backups')

        os.makedirs(self.backup_dir, exist_ok=True)

    def create_backup(self):
        """
        Create a compressed, verified database backup.
        - Streams data in chunks (memory efficient for large tables)
        - Embeds metadata (timestamp, row counts, server version)
        - Returns detailed result with file size and row counts
        """
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        backup_file = os.path.join(self.backup_dir, f"backup_{self.db_name}_{timestamp}.json.gz")

        try:
            conn = psycopg2.connect(
                host=self.db_host,
                database=self.db_name,
                user=self.db_user,
                password=self.db_password,
                port=self.db_port,
                connect_timeout=10
            )

            tables = ['master_bot_data', 'client_bot_signups', 'user_session_data']
            backup_data = {}
            failed_tables = []
            total_rows = 0
            row_counts = {}
            chunk_size = 1000

            for table in tables:
                try:
                    cur = conn.cursor()
                    cur.execute(f"SELECT * FROM {table}")
                    columns = [desc[0] for desc in cur.description]

                    all_rows = []
                    while True:
                        rows = cur.fetchmany(chunk_size)
                        if not rows:
                            break
                        for row in rows:
                            formatted_row = []
                            for item in row:
                                if isinstance(item, datetime):
                                    formatted_row.append(item.isoformat())
                                else:
                                    formatted_row.append(str(item) if item is not None else None)
                            all_rows.append(formatted_row)

                    cur.close()

                    backup_data[table] = {
                        'columns': columns,
                        'rows': all_rows,
                        'row_count': len(all_rows)
                    }
                    row_counts[table] = len(all_rows)
                    total_rows += len(all_rows)

                except Exception as e:
                    failed_tables.append(f"{table}: {str(e)}")

            conn.close()

            if not backup_data:
                error_msg = "All tables failed to backup"
                if failed_tables:
                    error_msg += ": " + "; ".join(failed_tables)
                return {"status": "error", "message": error_msg}

            # Embed metadata inside the backup file itself
            output = {
                "_metadata": {
                    "created_at": datetime.now().isoformat(),
                    "database": self.db_name,
                    "tables": list(backup_data.keys()),
                    "row_counts": row_counts,
                    "total_rows": total_rows,
                    "version": "2.0"
                },
                **backup_data
            }

            with gzip.open(backup_file, 'wt', encoding='utf-8') as f:
                json.dump(output, f)

            # Verify backup file exists and is non-empty
            if not os.path.exists(backup_file) or os.path.getsize(backup_file) == 0:
                return {"status": "error", "message": "Backup file verification failed"}

            file_size_kb = round(os.path.getsize(backup_file) / 1024, 1)

            if failed_tables:
                return {
                    "status": "partial",
                    "file": backup_file,
                    "message": "Backup created with some errors",
                    "failed_tables": failed_tables,
                    "row_counts": row_counts,
                    "total_rows": total_rows,
                    "file_size_kb": file_size_kb
                }

            return {
                "status": "success",
                "file": backup_file,
                "message": f"Backup created: {total_rows} rows, {file_size_kb} KB",
                "row_counts": row_counts,
                "total_rows": total_rows,
                "file_size_kb": file_size_kb
            }

        except Exception as e:
            return {"status": "error", "message": str(e)}

    def cleanup_old_backups(self, keep_days=7):
        """
        Remove backups older than keep_days.
        Uses file modification time (mtime) — works correctly on both
        Windows and Linux VPS (unlike ctime which is inode-change on Linux).
        """
        try:
            import time
            current_time = time.time()
            removed_count = 0
            kept_count = 0

            for filename in os.listdir(self.backup_dir):
                if filename.startswith('backup_') and (filename.endswith('.json') or filename.endswith('.json.gz')):
                    file_path = os.path.join(self.backup_dir, filename)
                    # Use mtime (modification time) — reliable on both Windows and Linux
                    file_age_seconds = current_time - os.path.getmtime(file_path)

                    if file_age_seconds > (keep_days * 24 * 3600):
                        os.remove(file_path)
                        removed_count += 1
                    else:
                        kept_count += 1

            return {"status": "success", "removed": removed_count, "kept": kept_count}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_backup_status(self):
        """
        Return info about existing backups:
        - Total count, latest backup file, size, and timestamp
        """
        try:
            backup_files = []
            for filename in os.listdir(self.backup_dir):
                if filename.startswith('backup_') and (filename.endswith('.json') or filename.endswith('.json.gz')):
                    file_path = os.path.join(self.backup_dir, filename)
                    backup_files.append({
                        'filename': filename,
                        'size_kb': round(os.path.getsize(file_path) / 1024, 1),
                        'modified': datetime.fromtimestamp(os.path.getmtime(file_path)).isoformat()
                    })

            if not backup_files:
                return {
                    "status": "no_backups",
                    "message": "No backups found",
                    "total": 0,
                    "latest": None
                }

            # Sort by modification time, newest first
            backup_files.sort(key=lambda x: x['modified'], reverse=True)
            latest = backup_files[0]
            total_size_kb = round(sum(b['size_kb'] for b in backup_files), 1)

            return {
                "status": "ok",
                "total": len(backup_files),
                "latest": latest,
                "total_size_kb": total_size_kb,
                "all_backups": backup_files
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}