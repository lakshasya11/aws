import os
import gzip
import json
import psycopg2
from psycopg2.extras import execute_batch
from dotenv import load_dotenv
from datetime import datetime

load_dotenv()

DB_CONFIG = {
    'host': os.getenv('DB_HOST', 'localhost'),
    'database': os.getenv('DB_NAME', 'trading_master_db'),
    'user': os.getenv('DB_USER', 'postgres'),
    'password': os.getenv('DB_PASSWORD'),
    'port': os.getenv('DB_PORT', '5432')
}

BACKUP_DIR = os.getenv('BACKUP_DIR', './backups')

def get_latest_backup():
    """Find the most recent backup file"""
    if not os.path.exists(BACKUP_DIR):
        raise FileNotFoundError(f"Backup directory not found: {BACKUP_DIR}")
    
    backups = [f for f in os.listdir(BACKUP_DIR) if f.endswith('.json.gz')]
    if not backups:
        raise FileNotFoundError("No backup files found")
    
    backups.sort(reverse=True)
    return os.path.join(BACKUP_DIR, backups[0])

def load_backup(backup_file):
    """Load and decompress backup file"""
    print(f"Loading backup: {backup_file}")
    with gzip.open(backup_file, 'rt', encoding='utf-8') as f:
        data = json.load(f)
    
    # Convert to standard format if needed
    if 'tables' not in data:
        # Old format: {table_name: {columns: [], rows: []}}
        return {'timestamp': 'unknown', 'tables': data}
    return data

def restore_table(conn, table_name, table_data):
    """Clear table and restore data"""
    if not isinstance(table_data, dict) or 'rows' not in table_data or not table_data['rows']:
        print(f"  No data for {table_name}, skipping")
        return
    
    cursor = conn.cursor()
    
    try:
        print(f"  Clearing {table_name}...")
        cursor.execute(f"TRUNCATE TABLE {table_name} CASCADE")
        
        columns = table_data['columns']
        rows = table_data['rows']
        placeholders = ','.join(['%s'] * len(columns))
        insert_sql = f"INSERT INTO {table_name} ({','.join(columns)}) VALUES ({placeholders})"
        
        print(f"  Inserting {len(rows)} rows into {table_name}...")
        execute_batch(cursor, insert_sql, rows, page_size=1000)
        
        conn.commit()
        print(f"  [OK] Restored {len(rows)} rows to {table_name}")
        
    except Exception as e:
        conn.rollback()
        print(f"  [ERROR] {table_name}: {e}")
        raise

def restore_database(backup_file=None):
    """Main restore function"""
    try:
        # Get backup file
        if not backup_file:
            backup_file = get_latest_backup()
        
        # Load backup data
        backup_data = load_backup(backup_file)
        
        print(f"\nBackup timestamp: {backup_data.get('timestamp', 'Unknown')}")
        print(f"Tables in backup: {len(backup_data.get('tables', {}))}\n")
        
        # Connect to database
        print("Connecting to database...")
        conn = psycopg2.connect(**DB_CONFIG)
        
        # Restore each table
        tables = backup_data.get('tables', {})
        for table_name, table_data in tables.items():
            print(f"\nRestoring {table_name}...")
            restore_table(conn, table_name, table_data)
        
        conn.close()
        print("\n✓ Database restore completed successfully!")
        
    except Exception as e:
        print(f"\n✗ Restore failed: {e}")
        raise

if __name__ == '__main__':
    import sys
    
    print("=" * 60)
    print("DATABASE RESTORE UTILITY")
    print("=" * 60)
    
    # Optional: specify backup file as command line argument
    backup_file = sys.argv[1] if len(sys.argv) > 1 else None
    
    if not backup_file:
        print("\nWARNING: This will restore from the LATEST backup.")
    else:
        print(f"\nWARNING: This will restore from: {backup_file}")
    
    print("WARNING: All existing data will be DELETED and REPLACED!")
    
    confirm = input("\nType 'YES' to proceed: ")
    
    if confirm == 'YES':
        restore_database(backup_file)
    else:
        print("Restore cancelled.")
