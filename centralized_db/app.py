import logging
from logging.handlers import RotatingFileHandler
import os
import json
from datetime import datetime
import pytz
from threading import Timer
import threading
import time

# TIMEZONE CONFIGURATION
IST = pytz.timezone("Asia/Kolkata")

def now_ist():
    return datetime.now(IST)
from flask import Flask, request, jsonify, render_template, g, send_from_directory
from markupsafe import escape
from functools import wraps


from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import psycopg2
from psycopg2 import pool, sql
from dotenv import load_dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from backup_manager import BackupManager

load_dotenv(os.path.join(os.path.dirname(__file__), '.env'))

# Setup Rotating Logger
handler = RotatingFileHandler(
    "server.log",
    maxBytes=5_000_000,
    backupCount=5
)
logging.basicConfig(
    level=logging.WARNING,
    handlers=[handler, logging.StreamHandler()], # Log to both file and terminal
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Restrict CORS to specific origins
allowed_origins = os.getenv('ALLOWED_IPS', '127.0.0.1').split(',')
if '0.0.0.0' in allowed_origins:
    # VPS mode: allow all origins
    CORS(app)
else:
    allowed_origins = [f"http://{ip}:5004" for ip in allowed_origins]
    CORS(app, origins=allowed_origins)

# Rate Limiting
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["50 per minute"],
    storage_uri="memory://"
)

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'),
                               'favicon.png', mimetype='image/png')
logging.getLogger('werkzeug').setLevel(logging.INFO)
logging.getLogger('apscheduler').setLevel(logging.WARNING)

# ── Security Headers ──────────────────────────────────────────────────────────
@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Cache-Control'] = 'no-store'
    return response

# Security: Set secret key for session management
app.secret_key = os.getenv('SECRET_KEY', os.urandom(24))

# API Key Authentication
# IMPORTANT: Default matches PC3/login CENTRAL_API_KEY to avoid mismatches
API_KEY = os.getenv('API_KEY', 'TradingBot2025SecureKey!@#')

# Dashboard Authentication
DASHBOARD_USERNAME = os.getenv('DASHBOARD_USERNAME', 'admin')
DASHBOARD_PASSWORD = os.getenv('DASHBOARD_PASSWORD', 'changeme')
ALLOWED_IPS = os.getenv('ALLOWED_IPS', '127.0.0.1').split(',')
REQUIRE_DASHBOARD_AUTH = os.getenv('REQUIRE_DASHBOARD_AUTH', 'True').lower() == 'true'

def check_ip_allowed():
    """Check if request IP is in allowed list. '0.0.0.0' means allow all (VPS mode)."""
    if '0.0.0.0' in ALLOWED_IPS:
        return True  # VPS mode: allow all IPs, rely on username/password auth
    client_ip = request.remote_addr
    return client_ip in ALLOWED_IPS

def require_dashboard_auth(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # Check IP first
        if not check_ip_allowed():
            logger.warning(f"Unauthorized dashboard access from {request.remote_addr}")
            return jsonify({"status": "error", "message": "Access denied"}), 403
        
        # Skip auth if disabled
        if not REQUIRE_DASHBOARD_AUTH:
            return f(*args, **kwargs)
        
        # Check basic auth
        auth = request.authorization
        if not auth or auth.username != DASHBOARD_USERNAME or auth.password != DASHBOARD_PASSWORD:
            return jsonify({"status": "error", "message": "Authentication required"}), 401, {
                'WWW-Authenticate': 'Basic realm="Dashboard Login"'
            }
        return f(*args, **kwargs)
    return decorated_function

def require_api_key(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        api_key = request.headers.get('X-API-KEY')
        if api_key != API_KEY:
            logger.warning(f"Unauthorized API access attempt from {request.remote_addr}. Headers: {dict(request.headers)}")
            return jsonify({"status": "error", "message": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated_function

# Initialize backup manager
backup_manager = BackupManager()

# Setup APScheduler for Backups
scheduler = BackgroundScheduler()

def scheduled_backup():
    """Run a backup. Backups are NEVER auto-deleted — all history is preserved."""
    with app.app_context():
        logger.info("Running scheduled backup...")
        result = backup_manager.create_backup()
        if result['status'] == 'success':
            # NOTE: cleanup_old_backups() intentionally removed — keep ALL backups permanently
            logger.info(f"Scheduled backup successful: {result['file']} | {result.get('total_rows', '?')} rows | {result.get('file_size_kb', '?')} KB")
        elif result['status'] == 'partial':
            # NOTE: cleanup_old_backups() intentionally removed — keep ALL backups permanently
            logger.warning(f"Partial backup: {result['file']}, Failed: {result.get('failed_tables', [])}")
        else:
            logger.error(f"Scheduled backup failed: {result['message']}")

# Hourly backup
scheduler.add_job(scheduled_backup, 'interval', hours=1, id='hourly_backup')
# Daily backup at midnight IST (keeps a guaranteed daily snapshot)
scheduler.add_job(scheduled_backup, 'cron', hour=0, minute=0, id='daily_backup', timezone='Asia/Kolkata')
scheduler.start()

# ── Startup Backup ────────────────────────────────────────────────────────────
# Run an immediate backup in a background thread when the server starts,
# so there is always a fresh backup from today onwards.
def _startup_backup():
    time.sleep(5)  # Wait 5s for DB pool to initialise before backing up
    logger.info("Running startup backup...")
    result = backup_manager.create_backup()
    if result['status'] == 'success':
        logger.info(f"Startup backup successful: {result['file']} | {result.get('total_rows', '?')} rows | {result.get('file_size_kb', '?')} KB")
    elif result['status'] == 'partial':
        logger.warning(f"Startup backup partial: {result['file']}, Failed: {result.get('failed_tables', [])}")
    else:
        logger.error(f"Startup backup failed: {result['message']}")

threading.Thread(target=_startup_backup, daemon=True, name="startup-backup").start()

# Connection pool
connection_pool = None

def init_connection_pool():
    global connection_pool
    if connection_pool is None:
        try:
            # Dynamic pool sizing based on expected concurrent bots
            min_conn = int(os.getenv('DB_POOL_MIN', '2'))
            max_conn = int(os.getenv('DB_POOL_MAX', '20'))
            
            connection_pool = psycopg2.pool.ThreadedConnectionPool(
                min_conn, max_conn,
                host=os.getenv('DB_HOST', 'localhost'),
                database=os.getenv('DB_NAME', 'trading_master_db'),
                user=os.getenv('DB_USER', 'postgres'),
                password=os.getenv('DB_PASSWORD'),
                port=os.getenv('DB_PORT', '5432'),
                connect_timeout=10,
                keepalives_idle=600,
                keepalives_interval=30,
                keepalives_count=3
            )
            print(f"Connection pool initialized: {min_conn}-{max_conn} connections")
        except Exception as e:
            print(f"Failed to initialize connection pool: {e}")
            connection_pool = None

TABLE_MAP = {
    'master_bot_data': 'master_bot_data',
    'client_bot_signups': 'client_bot_signups',
    'daily_trading_sessions': 'user_session_data'
}

def normalize_client_id(client_id):
    """Standardize client_id by stripping whitespace"""
    return client_id.strip() if client_id else client_id

def get_db():
    """
    Retrieves a thread-safe database connection from the pool or creates 
    a direct connection if the pool is unavailable. Includes retry logic.
    """
    if 'db' not in g:
        max_retries = 3
        retry_delay = 2
        
        for attempt in range(max_retries):
            try:
                if connection_pool is None:
                    init_connection_pool()
                
                if connection_pool is not None:
                    g.db = connection_pool.getconn()
                    g.from_pool = True
                else:
                    g.db = psycopg2.connect(
                        host=os.getenv('DB_HOST', 'localhost'),
                        database=os.getenv('DB_NAME', 'trading_master_db'),
                        user=os.getenv('DB_USER', 'postgres'),
                        password=os.getenv('DB_PASSWORD'),
                        port=os.getenv('DB_PORT', '5432'),
                        connect_timeout=5
                    )
                    g.from_pool = False
                return g.db
            except Exception as e:
                logger.error(f"Database connection attempt {attempt + 1} failed: {e}")
                if attempt < max_retries - 1:
                    time.sleep(retry_delay)
                else:
                    raise e
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    db = g.pop('db', None)
    from_pool = g.pop('from_pool', False)
    if db is not None:
        try:
            if from_pool and connection_pool is not None:
                connection_pool.putconn(db)
            else:
                db.close()
        except Exception:
            try:
                db.close()
            except Exception:
                pass

def get_client_data(client_id, db_name):
    """
    Fetches processed records for a specific database table. 
    Handles special formatting for session data, client signups, and master bot records.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        table_name = TABLE_MAP.get(db_name)
        if table_name:
            if table_name == 'master_bot_data':
                # Show all master bot records, even if some fields (email/phone) are missing
                query = sql.SQL("""
                    SELECT name, email, phone, client_id, bot_id, created_at
                    FROM {}
                    ORDER BY created_at ASC, client_id ASC
                """).format(sql.Identifier(table_name))
            elif table_name == 'client_bot_signups':
                # Show all client signups; do not hide rows just because some details are blank
                query = sql.SQL("""
                    SELECT client_id, username, email, phone, aadhar, qr_key, created_at
                    FROM {}
                    ORDER BY id ASC
                """).format(sql.Identifier(table_name))
            elif table_name == 'user_session_data':
                    query = sql.SQL("""
                        SELECT session_date, client_id,
                            MAX(username) as username,
                            MAX(kite_id) as kite_id,
                            COALESCE(NULLIF(MAX(kite_username), ''), 'Unknown') as kite_username,
                            COUNT(*) as total_sessions
                        FROM {}
                        WHERE client_id IS NOT NULL AND client_id != ''
                        GROUP BY session_date, client_id
                        ORDER BY session_date DESC, client_id ASC
                    """).format(sql.Identifier(table_name))

            else:
                query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(table_name))
            cur.execute(query)
        else:
            return [], []
        columns = [desc[0] for desc in cur.description]
        rows = cur.fetchall()
        
        # Add sequential SL numbers and format datetime
        if table_name in ['master_bot_data', 'client_bot_signups', 'user_session_data'] and rows:
            formatted_rows = []
            for i, row in enumerate(rows, 1):  # Start from 1
                row_list = [i] + list(row)  # Add sequential SL number at start
                # Format datetime columns
                for j in range(len(row_list)):
                    if isinstance(row_list[j], datetime):
                        row_list[j] = row_list[j].strftime('%d-%b-%Y')
                    elif hasattr(row_list[j], 'strftime'):  # Handle date objects
                        row_list[j] = row_list[j].strftime('%d-%b-%Y')
                formatted_rows.append(tuple(row_list))
            rows = formatted_rows
            columns = ['sl_number'] + columns
        
        return columns, rows
    except Exception as e:
        logging.error(f"Database error in get_client_data: {e}")
        return [], []

@app.route('/')
@limiter.limit("15 per minute")  # brute-force protection
@require_dashboard_auth
def database_viewer():
    return render_template('database_viewer.html', db_views=sorted(TABLE_MAP.keys()))

@app.route("/health", methods=["GET"])
@limiter.exempt
def health():
    """Enhanced health check with database latency and disk space monitoring"""
    health_status = {
        "status": "OK",
        "timestamp": now_ist().isoformat(),
        "checks": {}
    }
    
    try:
        # Database connection check with latency
        start_time = time.time()
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        db_latency = round((time.time() - start_time) * 1000, 2)  # ms
        cur.close()
        
        health_status["checks"]["database"] = {
            "status": "healthy",
            "latency_ms": db_latency,
            "message": f"Connected ({db_latency}ms)"
        }
        
        # Disk space check for backups
        backup_dir = os.getenv('BACKUP_DIR', './backups')
        if os.path.exists(backup_dir):
            import shutil
            total, used, free = shutil.disk_usage(backup_dir)
            free_gb = free // (2**30)
            total_gb = total // (2**30)
            free_percent = round((free / total) * 100, 1)
            
            disk_status = "healthy" if free_percent > 10 else "warning" if free_percent > 5 else "critical"
            
            health_status["checks"]["disk_space"] = {
                "status": disk_status,
                "free_gb": free_gb,
                "total_gb": total_gb,
                "free_percent": free_percent,
                "message": f"{free_gb}GB free ({free_percent}%)"
            }
        
        # Connection pool status
        if connection_pool:
            health_status["checks"]["connection_pool"] = {
                "status": "healthy",
                "message": "Active"
            }
        
        # Check if any check failed
        if any(check["status"] in ["critical", "unhealthy"] for check in health_status["checks"].values()):
            health_status["status"] = "DEGRADED"
        elif any(check["status"] == "warning" for check in health_status["checks"].values()):
            health_status["status"] = "WARNING"
        
        return jsonify(health_status), 200
        
    except Exception as e:
        health_status["status"] = "DOWN"
        health_status["checks"]["database"] = {
            "status": "unhealthy",
            "error": str(e)
        }
        return jsonify(health_status), 500

@app.route('/view_data')
@limiter.limit("15 per minute")  # brute-force protection
@require_dashboard_auth
def view_data():
    db_name = request.args.get('db', '')
    from_table = request.args.get('from', '')
    
    # Input validation and sanitization
    if not db_name or db_name not in TABLE_MAP:
        return render_template('view_data.html', db_name='', columns=[], rows=[], error="Invalid or missing database name")
    
    columns, rows = get_client_data(None, db_name)
    if db_name == 'master_bot_data' and columns:
        display_columns = []
        for col in columns:
            if col == 'sl_number':
                display_columns.append('SL No')
            elif col == 'client_id':
                display_columns.append('Client ID')
            elif col == 'bot_id':
                display_columns.append('Bot ID')
            elif col == 'created_at':
                display_columns.append('Created At')
            else:
                display_columns.append(col.title())
        columns = display_columns
    elif db_name == 'client_bot_signups' and columns:
        display_columns = []
        for col in columns:
            if col == 'sl_number':
                display_columns.append('SL No')
            elif col == 'client_id':
                display_columns.append('Client ID')
            elif col == 'qr_key':
                display_columns.append('QR Key')
            elif col == 'created_at':
                display_columns.append('Created At')
            else:
                display_columns.append(col.title())
        columns = display_columns
    elif db_name == 'daily_trading_sessions' and columns:
        display_columns = []
        for col in columns:
            if col == 'sl_number':
                display_columns.append('SL No')
            elif col == 'client_id':
                display_columns.append('Client ID')
            elif col == 'username':
                display_columns.append('Login Username')
            elif col == 'session_date':
                display_columns.append('Date')
            elif col == 'kite_id':
                display_columns.append('Kite ID')
            elif col == 'kite_username':
                display_columns.append('Zerodha User Name')
            elif col == 'total_sessions':
                display_columns.append('Total Sessions')
            elif col == 'session_type':
                display_columns.append('Type')
            elif col == 'session_duration':
                display_columns.append('Duration')
            elif col == 'session_status':
                display_columns.append('Status')
            else:
                display_columns.append(col.title())
        columns = display_columns
    return render_template('view_data.html', db_name=db_name, columns=columns, rows=rows, from_table=from_table)

@app.route('/api/monitor')
@limiter.exempt
def monitor_dashboard():
    """System monitoring dashboard data"""
    try:
        conn = get_db()
        cur = conn.cursor()
        
        # Total statistics
        cur.execute("SELECT COUNT(*) FROM master_bot_data")
        total_bots = cur.fetchone()[0]
        
        cur.execute("SELECT COUNT(*) FROM client_bot_signups")
        total_signups = cur.fetchone()[0]
        
        cur.execute("SELECT COUNT(*) FROM user_session_data")
        total_sessions = cur.fetchone()[0]
        
        cur.execute("SELECT COUNT(*) FROM user_session_data WHERE logout_time IS NULL")
        active_sessions = cur.fetchone()[0]
        
        # Today's stats
        cur.execute("SELECT COUNT(*), COALESCE(SUM(total_trades), 0), COALESCE(SUM(net_pnl), 0) FROM user_session_data WHERE session_date = CURRENT_DATE")
        today_data = cur.fetchone()
        
        # Last 7 days PnL trend
        cur.execute("""
            SELECT session_date, COALESCE(SUM(net_pnl), 0) as daily_pnl
            FROM user_session_data
            WHERE session_date >= CURRENT_DATE - INTERVAL '6 days'
            GROUP BY session_date
            ORDER BY session_date
        """)
        pnl_trend = [{"date": row[0].strftime('%Y-%m-%d'), "pnl": float(row[1])} for row in cur.fetchall()]
        
        return jsonify({
            "status": "success",
            "stats": {
                "total_bots": total_bots,
                "total_signups": total_signups,
                "total_sessions": total_sessions,
                "active_sessions": active_sessions,
                "today": {
                    "sessions": today_data[0],
                    "trades": today_data[1],
                    "pnl": float(today_data[2])
                }
            },
            "pnl_trend": pnl_trend
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/get-latest-data/<table_name>')
def get_latest_data(table_name):
    # Validate table name
    if table_name not in TABLE_MAP:
        return jsonify({'status': 'error', 'message': 'Invalid table name'}), 400
    
    try:
        columns, rows = get_client_data(None, table_name)
        
        # Format columns based on table type
        if table_name == 'master_bot_data' and columns:
            display_columns = []
            for col in columns:
                if col == 'sl_number':
                    display_columns.append('SL No')
                elif col == 'client_id':
                    display_columns.append('Client ID')
                elif col == 'bot_id':
                    display_columns.append('Bot ID')
                elif col == 'created_at':
                    display_columns.append('Created At')
                else:
                    display_columns.append(col.title())
            columns = display_columns
        elif table_name == 'client_bot_signups' and columns:
            display_columns = []
            for col in columns:
                if col == 'sl_number':
                    display_columns.append('SL No')
                elif col == 'client_id':
                    display_columns.append('Client ID')
                elif col == 'qr_key':
                    display_columns.append('QR Key')
                elif col == 'created_at':
                    display_columns.append('Created At')
                else:
                    display_columns.append(col.title())
            columns = display_columns
        elif table_name == 'daily_trading_sessions' and columns:
            display_columns = []
            for col in columns:
                if col == 'sl_number':
                    display_columns.append('SL No')
                elif col == 'client_id':
                    display_columns.append('Client ID')
                elif col == 'username':
                    display_columns.append('Login Username')
                elif col == 'session_date':
                    display_columns.append('Date')
                elif col == 'kite_id':
                    display_columns.append('Kite ID')
                elif col == 'kite_username':
                    display_columns.append('Zerodha User Name')
                elif col == 'total_sessions':
                    display_columns.append('Total Sessions')
                else:
                    display_columns.append(col.title())
            columns = display_columns
        
        return jsonify({
            'status': 'success',
            'columns': columns,
            'rows': rows
        })
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

# Fallback route for missing table name
@app.route('/api/get-latest-data/', defaults={'table_name': None})
@app.route('/api/get-latest-data', defaults={'table_name': None})
def get_latest_data_fallback(table_name):
    return jsonify({'status': 'error', 'message': 'Table name is required'}), 400

@app.route('/api/sync-signup', methods=['GET', 'POST'])
@limiter.limit("30 per minute")
@require_api_key
def sync_signup():
    if request.method == 'GET':
        data = request.args.to_dict()
        if not data:
            return jsonify({
                "status": "ready",
                "message": "Signup sync endpoint is ready. Send POST with JSON data or GET with query params.",
                "expected_fields": ["client_id", "username", "email", "phone", "aadhar", "qr_key"]
            }), 200
    else:
        data = request.get_json(silent=True) or request.form.to_dict()
    
    if not data:
        return jsonify({"status": "error", "message": "No data provided"}), 400

    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        
        client_id = normalize_client_id(data.get('client_id'))
        
        if 'name' in data:
            name = data.get('name')
            email = data.get('email')
            phone = data.get('phone')
            bot_id = data.get('bot_id')
            
            if not client_id or not name or not email:
                return jsonify({"status": "error", "message": "client_id, name, and email are required"}), 400
            
            cur.execute("SELECT 1 FROM master_bot_data WHERE client_id = %s", (client_id,))
            existing = cur.fetchone()
            
            if existing:
                sql_update = """
                    UPDATE master_bot_data 
                    SET name = %s, email = %s, phone = %s, bot_id = %s, created_at = CURRENT_TIMESTAMP
                    WHERE client_id = %s
                """
                cur.execute(sql_update, (name, email, phone, bot_id, client_id))
            else:
                sql_insert = """
                    INSERT INTO master_bot_data (client_id, bot_id, name, email, phone, created_at)
                    VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                """
                cur.execute(sql_insert, (client_id, bot_id, name, email, phone))
        
        elif 'username' in data:
            username = data.get('username')
            email = data.get('email')
            phone = data.get('phone')
            aadhar = data.get('aadhar')
            qr_key = data.get('qr_key')
            
            if not client_id or not username or not email:
                return jsonify({"status": "error", "message": "client_id, username, and email are required"}), 400
            
            # 1) Upsert into client_bot_signups
            cur.execute("SELECT id FROM client_bot_signups WHERE client_id = %s", (client_id,))
            existing = cur.fetchone()
            
            if existing:
                sql_update = """
                    UPDATE client_bot_signups 
                    SET username = %s, email = %s, phone = %s, aadhar = %s, qr_key = %s, created_at = CURRENT_TIMESTAMP
                    WHERE client_id = %s
                """
                cur.execute(sql_update, (username, email, phone, aadhar, qr_key, client_id))
            else:
                sql_insert = """
                    INSERT INTO client_bot_signups (client_id, username, email, phone, aadhar, qr_key, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                """
                cur.execute(sql_insert, (client_id, username, email, phone, aadhar, qr_key))

            # 2) Ensure there is a corresponding master_bot_data row for this client as well.
            # This avoids needing separate env/config per user; master_bot_data becomes a
            # deduplicated view of all clients with basic contact info.
            cur.execute("SELECT 1 FROM master_bot_data WHERE client_id = %s", (client_id,))
            master_exists = cur.fetchone()
            default_bot_id = "CLIENT_BOT"
            if master_exists:
                cur.execute("""
                    UPDATE master_bot_data
                    SET bot_id = COALESCE(bot_id, %s),
                        name   = COALESCE(%s, name),
                        email  = COALESCE(%s, email),
                        phone  = COALESCE(%s, phone),
                        created_at = COALESCE(created_at, CURRENT_TIMESTAMP)
                    WHERE client_id = %s
                """, (default_bot_id, username, email, phone, client_id))
            else:
                cur.execute("""
                    INSERT INTO master_bot_data (client_id, bot_id, name, email, phone, created_at)
                    VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                """, (client_id, default_bot_id, username, email, phone))
        
        conn.commit()
        
        logger.info(json.dumps({
            "event": "sync_signup",
            "client_id": client_id,
            "type": "master_bot_data" if 'name' in data else "client_signup",
            "timestamp": now_ist().isoformat()
        }))
        
        return jsonify({"status": "success", "message": "Data synced successfully", "client_id": client_id}), 201
        
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/trade-update', methods=['POST'])
@limiter.limit("100 per minute")
@require_api_key
def update_trade_data():
    """Receive real-time trade updates from PC3 with sync flag and time-based protection"""
    data = request.json
    if not data:
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400
    
    conn = None
    try:
        # Time-based protection with 5-minute grace period
        current_time = now_ist()
        market_close = current_time.replace(hour=15, minute=30, second=0, microsecond=0)
        grace_period_end = current_time.replace(hour=15, minute=35, second=0, microsecond=0)
        
        if current_time > grace_period_end:
            return jsonify({"status": "ignored", "message": "Market closed - updates blocked after 3:35 PM"}), 200
        
        client_id = normalize_client_id(data.get('client_id'))
        total_trades = data.get('total_trades', 0)
        net_pnl = data.get('net_pnl', 0.0)
        is_final_sync = data.get('is_final_sync', False)

        if not client_id:
            return jsonify({"status": "error", "message": "client_id is required"}), 400

        # Coerce types defensively (bots sometimes send strings)
        try:
            total_trades = int(total_trades)
        except Exception:
            total_trades = 0
        try:
            net_pnl = float(net_pnl)
        except Exception:
            net_pnl = 0.0

        conn = get_db()
        cur = conn.cursor()
        
        # When this is the final sync from the bot, also stamp a logout_time so
        # centralized dashboards stop showing the session as "Active".
        if is_final_sync:
            final_logout_time = now_ist()
            cur.execute("""
                UPDATE user_session_data 
                SET total_trades = %s,
                    net_pnl = %s,
                    logout_time = COALESCE(logout_time, %s)
                WHERE client_id = %s AND logout_time IS NULL
            """, (total_trades, net_pnl, final_logout_time, client_id))
        else:
            cur.execute("""
                UPDATE user_session_data 
                SET total_trades = %s,
                    net_pnl = %s
                WHERE client_id = %s AND logout_time IS NULL
            """, (total_trades, net_pnl, client_id))
        
        conn.commit()
        
        logger.info(json.dumps({
            "event": "trade_update",
            "client_id": client_id,
            "trades": total_trades,
            "net_pnl": net_pnl,
            "finalized": is_final_sync,
            "timestamp": now_ist().isoformat()
        }))
        
        return jsonify({"status": "success"}), 200
        
    except Exception as e:
        logger.exception("Trade update failed")
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/sync-session', methods=['POST'])
@limiter.limit("30 per minute")
@require_api_key
def sync_session():
    data = request.get_json()
    if not data:
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400
    
    logger.info(json.dumps({
        "event": "sync_session_received",
        "client_id": data.get('client_id'),
        "username": data.get('username'),
        "kite_id": data.get('kite_id'),
        "mode": data.get('mode'),
        "is_login": data.get('logout_time') is None,
        "timestamp": now_ist().isoformat()
    }))
    
    conn = None
    try:
        conn = get_db()
        cur = conn.cursor()
        
        client_id = normalize_client_id(data.get('client_id'))
        session_date = data.get('session_date')
        login_time = data.get('login_time')
        logout_time = data.get('logout_time')
        kite_id = data.get('kite_id')
        username = data.get('username')
        kite_username = data.get('kite_username')
        mode = data.get('mode')
        total_trades = data.get('total_trades', 0)
        net_pnl = data.get('net_pnl', 0.00)
        gross_pnl = data.get('gross_pnl', 0.00)
        charges = data.get('charges', 0.00)
        
        if not client_id or not session_date or not login_time:
            return jsonify({"status": "error", "message": "client_id, session_date, and login_time are required"}), 400
        
        if not logout_time:
            cur.execute("""
                UPDATE user_session_data 
                SET logout_time = %s, 
                    mode = COALESCE(mode, 'AUTO-CLOSED')
                WHERE client_id = %s AND logout_time IS NULL
            """, (now_ist(), client_id))
            closed_count = cur.rowcount
            if closed_count > 0:
                print(f"Auto-closed {closed_count} existing sessions for {client_id}")
        
        cur.execute("""
            SELECT id FROM user_session_data 
            WHERE client_id = %s AND session_date = %s AND login_time = %s
        """, (client_id, session_date, login_time))
        
        existing = cur.fetchone()
        
        if existing:
            cur.execute("""
                UPDATE user_session_data
                SET logout_time = %s,
                    total_trades = %s,
                    net_pnl = %s,
                    gross_pnl = %s,
                    charges = %s,
                    kite_id = COALESCE(%s, kite_id),
                    username = COALESCE(%s, username),
                    kite_username = COALESCE(%s, kite_username),
                    mode = COALESCE(%s, mode)
                WHERE id = %s
            """, (logout_time, total_trades, net_pnl, gross_pnl, charges, kite_id, username, kite_username, mode, existing[0]))
        else:
            cur.execute("""
                INSERT INTO user_session_data 
                (client_id, kite_id, username, kite_username, session_date, login_time, logout_time, mode, total_trades, net_pnl, gross_pnl, charges)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (client_id, kite_id, username, kite_username, session_date, login_time, logout_time, mode, total_trades, net_pnl, gross_pnl, charges))
            
        conn.commit()
        logger.info(f"Session synced successfully for client {client_id}")
        return jsonify({"status": "success", "message": "Session synced successfully"}), 201

    except Exception as e:
        print(f"Error syncing session: {str(e)}")
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/session_details/<client_id>/<date>')
@limiter.exempt
@require_dashboard_auth
def session_details_page(client_id, date):
    from_table = request.args.get('from', 'daily_trading_sessions')
    orig_from = request.args.get('orig_from', '')
    search_term = request.args.get('search', '')
    range_type = request.args.get('range', '')
    
    if not client_id or not date:
        return render_template('session_details.html', client_id=client_id, columns=[], rows=[], summary=None, 
                               from_table=from_table, orig_from=orig_from, search_term=search_term, range_type=range_type)
    
    client_id = normalize_client_id(escape(client_id))
    date = escape(date.strip())
    
    # Validate and normalize date format
    if date.lower() != 'all':
        try:
            # Try standard ISO format first
            dt_obj = datetime.strptime(date, '%Y-%m-%d')
        except ValueError:
            try:
                # Try display format (DD-Mon-YYYY)
                dt_obj = datetime.strptime(date, '%d-%b-%Y')
                # Convert to YYYY-MM-DD for consistency in SQL
                date = dt_obj.strftime('%Y-%m-%d')
            except ValueError:
                print(f"Invalid date format received: {date}")
                return render_template('session_details.html', client_id=client_id, columns=[], rows=[], summary=None, 
                                       from_table=from_table, orig_from=orig_from, search_term=search_term, range_type=range_type)
    else:
        date = 'all'
    
    try:
        conn = get_db()
        cur = conn.cursor()
        
        # Safe search with aggressive data type casting
        if date == 'all':
             cur.execute("""
                SELECT session_date, login_time, logout_time, mode, 
                       COALESCE(total_trades, 0), COALESCE(net_pnl, 0.00),
                       COALESCE(gross_pnl, 0.00), COALESCE(charges, 0.00),
                       username, kite_id, kite_username
                FROM user_session_data 
                WHERE TRIM(client_id) = %s 
                ORDER BY session_date ASC, login_time ASC
            """, (client_id.strip(),))
        else:
            cur.execute("""
                SELECT session_date, login_time, logout_time, mode, 
                       COALESCE(total_trades, 0), COALESCE(net_pnl, 0.00),
                       COALESCE(gross_pnl, 0.00), COALESCE(charges, 0.00),
                       username, kite_id, kite_username
                FROM user_session_data 
                WHERE TRIM(client_id) = %s 
                AND session_date::date = %s::date
                ORDER BY login_time ASC
            """, (client_id.strip(), date))
        
        sessions = cur.fetchall()
        
        if sessions:
            # Sort sessions to ensure sequential processing
            sessions.sort(key=lambda x: x[1] if x[1] else datetime.min)
            
            max_seen_trades = 0
            last_valid_cum_pnl = 0
            last_valid_cum_gross = 0
            last_valid_cum_charges = 0
            last_date = None
            display_sessions = []
            
            for s in sessions:
                session_date = s[0]
                
                # RESET TRACKING IF DATE CHANGES (for 'all' view)
                if last_date is not None and session_date != last_date:
                    max_seen_trades = 0
                    last_valid_cum_pnl = 0
                    last_valid_cum_gross = 0
                    last_valid_cum_charges = 0
                last_date = session_date
                login_time = s[1]
                logout_time = s[2]
                mode = s[3]
                current_cum_trades = s[4] or 0
                current_cum_pnl = s[5] or 0
                current_cum_gross = s[6] or 0
                current_cum_charges = s[7] or 0
                username = s[8] or ''
                kite_id = s[9] or ''
                kite_username = s[10] or ''
                is_active = logout_time is None
                
                # Check for Monotonicity
                # If the current session report has FEWER trades than we've already seen, 
                # it is "stale" or "interleaved" data from a restarted process that hasn't synced.
                # OR it is a hard reset (Paper bot crash). We assume Reset if current < max.
                
                if current_cum_trades < max_seen_trades:
                    # Assume Reset: Treat baselines as 0
                    max_seen_trades = 0
                    last_valid_cum_pnl = 0
                    last_valid_cum_gross = 0
                    last_valid_cum_charges = 0
                
                # Calculate Delta against the last valid HIGH WATER mark
                delta_trades = current_cum_trades - max_seen_trades
                delta_pnl = current_cum_pnl - last_valid_cum_pnl
                
                # VISIBILITY CONTROL
                # Only display if positive trade activity occurred (Sequence advanced)
                # OR if the session is currently ACTIVE (so we can see it running)
                if delta_trades > 0 or is_active:
                    display_sessions.append((session_date, login_time, logout_time, mode, delta_trades, delta_pnl))
                    
                    # Update High Water Marks
                    # Only update if we are not just showing a stagnant active session
                    if delta_trades > 0:
                        max_seen_trades = current_cum_trades
                        last_valid_cum_pnl = current_cum_pnl
                        last_valid_cum_gross = current_cum_gross
                        last_valid_cum_charges = current_cum_charges
            
            sessions = display_sessions

            # Summary calculation logic with SEPARATE PAPER and LIVE totals
            total_sessions = len(sessions)
            active_sessions = sum(1 for s in sessions if s[2] is None)
            
            # Calculate PAPER totals (session-level deltas); mode comparison case-insensitive
            paper_sessions = sum(1 for s in sessions if (s[3] or '').upper() == 'PAPER')
            paper_trades = sum(s[4] for s in sessions if (s[3] or '').upper() == 'PAPER')
            paper_pnl = sum(s[5] for s in sessions if (s[3] or '').upper() == 'PAPER')
            
            # Calculate LIVE totals (session-level deltas)
            live_sessions = sum(1 for s in sessions if (s[3] or '').upper() == 'LIVE')
            live_trades = sum(s[4] for s in sessions if (s[3] or '').upper() == 'LIVE')
            live_pnl = sum(s[5] for s in sessions if (s[3] or '').upper() == 'LIVE')
            
            # Total trades and PnL based on session deltas
            total_trades = paper_trades + live_trades
            net_pnl = paper_pnl + live_pnl

            # Override totals for a specific day: SUM across all sessions (not latest row)
            # Bug fix: "latest row" was picking the active session (login_time DESC) which
            # often has 0/0 before trade-update arrives, causing summary to show 0 trades.
            # Each DB row stores per-session totals; summing gives correct day totals.
            if date != 'all':
                try:
                    cur.execute("""
                        SELECT 
                            COALESCE(SUM(COALESCE(total_trades, 0)), 0),
                            COALESCE(SUM(COALESCE(net_pnl, 0.00)), 0.00),
                            COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'PAPER' THEN COALESCE(total_trades, 0) ELSE 0 END), 0),
                            COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'PAPER' THEN COALESCE(net_pnl, 0.00) ELSE 0.00 END), 0.00),
                            COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'LIVE' THEN COALESCE(total_trades, 0) ELSE 0 END), 0),
                            COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'LIVE' THEN COALESCE(net_pnl, 0.00) ELSE 0.00 END), 0.00)
                        FROM user_session_data
                        WHERE TRIM(client_id) = %s
                          AND session_date::date = %s::date
                    """, (client_id.strip(), date))
                    sum_row = cur.fetchone()
                except Exception:
                    sum_row = None

                if sum_row:
                    total_trades = int(sum_row[0])
                    net_pnl = float(sum_row[1])
                    paper_trades = int(sum_row[2])
                    paper_pnl = float(sum_row[3])
                    live_trades = int(sum_row[4])
                    live_pnl = float(sum_row[5])
            
            # Determine summary mode
            mode = 'N/A'
            if sessions:
                active_session = next((s for s in sessions if s[2] is None), None)
                if active_session:
                    mode = active_session[3]
                else:
                    mode = sessions[-1][3]
            
            # Summary: [total_sessions, date, active_sessions, total_trades, net_pnl, mode, paper_sessions, paper_trades, paper_pnl, live_sessions, live_trades, live_pnl]
            summary = [total_sessions, date.title() if date == 'all' else date, active_sessions, total_trades, net_pnl, mode, paper_sessions, paper_trades, paper_pnl, live_sessions, live_trades, live_pnl]
            
            columns = ['Date', 'Login Time', 'Logout Time', 'Duration', 'Mode', 'Trades', 'Net PnL']
            formatted_rows = []
            for session in sessions:
                # Duration Calc - ensure we don't mix naive and timezone-aware datetimes
                duration_str = "-"
                login_time = session[1]
                logout_time = session[2]
                if login_time:
                    # Derive an end_time that matches the tz-awareness of login_time
                    if logout_time is None:
                        if getattr(login_time, "tzinfo", None) is not None:
                            end_time = datetime.now(login_time.tzinfo)
                        else:
                            end_time = datetime.now()
                    else:
                        end_time = logout_time

                    try:
                        # Normalise tz-awareness between login_time and end_time if needed
                        if getattr(login_time, "tzinfo", None) is not None and getattr(end_time, "tzinfo", None) is None:
                            end_time = end_time.replace(tzinfo=login_time.tzinfo)
                        elif getattr(login_time, "tzinfo", None) is None and getattr(end_time, "tzinfo", None) is not None:
                            end_time = end_time.replace(tzinfo=None)

                        diff = end_time - login_time
                        total_seconds = int(diff.total_seconds())
                        if total_seconds < 0:
                            total_seconds = 0
                        hours = total_seconds // 3600
                        mins = (total_seconds % 3600) // 60
                        secs = total_seconds % 60
                        duration_str = f"{hours:02d}:{mins:02d}:{secs:02d}"
                    except Exception:
                        # If anything goes wrong, keep duration as "-"
                        pass

                formatted_rows.append([
                    session[0].strftime('%d-%b-%Y') if session[0] else '',
                    session[1].strftime('%H:%M:%S') if session[1] else '',
                    session[2].strftime('%H:%M:%S') if session[2] else 'Active',
                    duration_str,
                    session[3] or '',
                    session[4],
                    f"₹{session[5]:.2f}"
                ])
            
            return render_template('session_details.html', client_id=client_id, columns=columns, rows=formatted_rows, 
                                   summary=summary, username=username, kite_id=kite_id, kite_username=kite_username, 
                                   from_table=from_table, orig_from=orig_from, search_term=search_term, range_type=range_type)
        
        return render_template('session_details.html', client_id=client_id, columns=[], rows=[], summary=None, 
                               from_table=from_table, orig_from=orig_from, search_term=search_term, range_type=range_type)
            
    except Exception as e:
        print(f"Error: {e}")
        return render_template('session_details.html', client_id=client_id, columns=[], rows=[], summary=None, 
                               from_table=from_table, orig_from=orig_from, search_term=search_term, range_type=range_type)





@app.route('/api/session_details_json/<client_id>/<date>')
@limiter.exempt
def session_details_json(client_id, date):
    try:
        client_id = normalize_client_id(client_id)
        formatted_date = date
        if date.lower() != 'all':
            try:
                 dt_obj = datetime.strptime(date, '%Y-%m-%d')
            except ValueError:
                try:
                    dt_obj = datetime.strptime(date, '%d-%b-%Y')
                    formatted_date = dt_obj.strftime('%Y-%m-%d')
                except ValueError:
                     return jsonify({'status': 'error', 'message': 'Invalid date'}), 400
        else:
            formatted_date = 'all'

        conn = get_db()
        cur = conn.cursor()
        
        # Same query as session_details_page
        if formatted_date == 'all':
            cur.execute("""
                SELECT session_date, login_time, logout_time, mode, 
                       COALESCE(total_trades, 0), COALESCE(net_pnl, 0.00),
                       COALESCE(gross_pnl, 0.00), COALESCE(charges, 0.00),
                       username, kite_id, kite_username
                FROM user_session_data 
                WHERE TRIM(client_id) = %s 
                ORDER BY session_date ASC, login_time ASC
            """, (client_id.strip(),))
        else:
            cur.execute("""
                SELECT session_date, login_time, logout_time, mode, 
                       COALESCE(total_trades, 0), COALESCE(net_pnl, 0.00),
                       COALESCE(gross_pnl, 0.00), COALESCE(charges, 0.00),
                       username, kite_id, kite_username
                FROM user_session_data 
                WHERE TRIM(client_id) = %s 
                AND session_date::date = %s::date
                ORDER BY login_time ASC
            """, (client_id.strip(), formatted_date))
        
        sessions = cur.fetchall()
        display_sessions = []
        if sessions:
             # Sort sessions
            sessions.sort(key=lambda x: x[1] if x[1] else datetime.min)
            
            max_seen_trades = 0
            last_valid_cum_pnl = 0
            last_valid_cum_gross = 0
            last_valid_cum_charges = 0
            last_date = None
            
            for s in sessions:
                session_date = s[0]
                
                # RESET TRACKING IF DATE CHANGES
                if last_date is not None and session_date != last_date:
                    max_seen_trades = 0
                    last_valid_cum_pnl = 0
                    last_valid_cum_gross = 0
                    last_valid_cum_charges = 0
                last_date = session_date
                login_time = s[1]
                logout_time = s[2]
                mode = s[3]
                current_cum_trades = s[4] or 0
                current_cum_pnl = s[5] or 0
                current_cum_gross = s[6] or 0
                current_cum_charges = s[7] or 0
                username = s[8] or ''
                kite_id = s[9] or ''
                kite_username = s[10] or ''
                is_active = logout_time is None
                
                if current_cum_trades < max_seen_trades:
                    max_seen_trades = 0
                    last_valid_cum_pnl = 0
                    last_valid_cum_gross = 0
                    last_valid_cum_charges = 0
                
                delta_trades = current_cum_trades - max_seen_trades
                delta_pnl = current_cum_pnl - last_valid_cum_pnl
                delta_gross = current_cum_gross - last_valid_cum_gross
                delta_charges = current_cum_charges - last_valid_cum_charges
                
                # Visibility Logic (Active OR Trades > 0)
                if delta_trades > 0 or is_active:
                    duration_str = "-"
                    if login_time:
                        # Derive an end_time that matches the tz-awareness of login_time
                        if logout_time is None:
                            if getattr(login_time, "tzinfo", None) is not None:
                                end_time = datetime.now(login_time.tzinfo)
                            else:
                                end_time = datetime.now()
                        else:
                            end_time = logout_time

                        # Handle case where dates might be different (overnight), though unlikely for day trading sessions
                        try:
                            # Normalise tz-awareness between login_time and end_time if needed
                            if getattr(login_time, "tzinfo", None) is not None and getattr(end_time, "tzinfo", None) is None:
                                end_time = end_time.replace(tzinfo=login_time.tzinfo)
                            elif getattr(login_time, "tzinfo", None) is None and getattr(end_time, "tzinfo", None) is not None:
                                end_time = end_time.replace(tzinfo=None)

                            diff = end_time - login_time
                            total_seconds = int(diff.total_seconds())
                            if total_seconds < 0:
                                total_seconds = 0
                            hours = total_seconds // 3600
                            mins = (total_seconds % 3600) // 60
                            secs = total_seconds % 60
                            duration_str = f"{hours:02d}:{mins:02d}:{secs:02d}"
                        except Exception:
                            pass

                    display_sessions.append({
                        'date': session_date.strftime('%d-%b-%Y') if session_date else '',
                        'login': login_time.strftime('%H:%M:%S') if login_time else '',
                        'logout': logout_time.strftime('%H:%M:%S') if logout_time else 'Active',
                        'duration': duration_str,
                        'mode': mode or '',
                        'trades': delta_trades,
                        'net_pnl': delta_pnl,
                        # 'gross_pnl': delta_gross, # Hidden as per request
                        # 'charges': delta_charges  # Hidden as per request
                    })
                    
                    if delta_trades > 0:
                        max_seen_trades = current_cum_trades
                        last_valid_cum_pnl = current_cum_pnl
                        last_valid_cum_gross = current_cum_gross
                        last_valid_cum_charges = current_cum_charges

        # Summary Calc with SEPARATE PAPER and LIVE totals
        total_sessions = len(display_sessions)
        active_sessions = sum(1 for s in display_sessions if s['logout'] == 'Active')
        
        # Calculate PAPER totals (session-level deltas); mode comparison case-insensitive
        paper_sessions = sum(1 for s in display_sessions if (s.get('mode') or '').upper() == 'PAPER')
        paper_trades = sum(s['trades'] for s in display_sessions if (s.get('mode') or '').upper() == 'PAPER')
        paper_pnl = sum(s['net_pnl'] for s in display_sessions if (s.get('mode') or '').upper() == 'PAPER')
        
        # Calculate LIVE totals (session-level deltas)
        live_sessions = sum(1 for s in display_sessions if (s.get('mode') or '').upper() == 'LIVE')
        live_trades = sum(s['trades'] for s in display_sessions if (s.get('mode') or '').upper() == 'LIVE')
        live_pnl = sum(s['net_pnl'] for s in display_sessions if (s.get('mode') or '').upper() == 'LIVE')
        
        # Total trades and PnL based on session deltas
        total_trades = paper_trades + live_trades
        net_pnl = paper_pnl + live_pnl

        # Override totals for a specific day: SUM across all sessions (not latest row)
        # Bug fix: "latest row" was picking the active session which often has 0/0.
        if formatted_date != 'all':
            try:
                cur.execute("""
                    SELECT 
                        COALESCE(SUM(COALESCE(total_trades, 0)), 0),
                        COALESCE(SUM(COALESCE(net_pnl, 0.00)), 0.00),
                        COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'PAPER' THEN COALESCE(total_trades, 0) ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'PAPER' THEN COALESCE(net_pnl, 0.00) ELSE 0.00 END), 0.00),
                        COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'LIVE' THEN COALESCE(total_trades, 0) ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN UPPER(COALESCE(mode, '')) = 'LIVE' THEN COALESCE(net_pnl, 0.00) ELSE 0.00 END), 0.00)
                    FROM user_session_data
                    WHERE TRIM(client_id) = %s
                      AND session_date::date = %s::date
                """, (client_id.strip(), formatted_date))
                sum_row = cur.fetchone()
            except Exception:
                sum_row = None

            if sum_row:
                total_trades = int(sum_row[0])
                net_pnl = float(sum_row[1])
                paper_trades = int(sum_row[2])
                paper_pnl = float(sum_row[3])
                live_trades = int(sum_row[4])
                live_pnl = float(sum_row[5])
        
        # Determine summary mode
        mode = 'N/A'
        if display_sessions:
             active_s = next((s for s in display_sessions if s['logout'] == 'Active'), None)
             if active_s:
                 mode = active_s['mode']
             else:
                 mode = display_sessions[-1]['mode']
        
        summary = {
            'sessions': total_sessions,
            'active': active_sessions,
            'trades': total_trades,
            'net_pnl': net_pnl,
            'mode': mode,
            'paper_sessions': paper_sessions,
            'paper_trades': paper_trades,
            'paper_pnl': paper_pnl,
            'live_sessions': live_sessions,
            'live_trades': live_trades,
            'live_pnl': live_pnl,
            'username': username if display_sessions else '',
            'kite_id': kite_id if display_sessions else '',
            'kite_username': kite_username if display_sessions else ''
        }
        
        return jsonify({
            'status': 'success',
            'rows': display_sessions,
            'summary': summary
        }), 200, {
            'Cache-Control': 'no-cache, no-store, must-revalidate',
            'Pragma': 'no-cache',
            'Expires': '0'
        }

    except Exception as e:
        print(f"API Error: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/api/test-pc3-payload', methods=['POST'])
def test_pc3_payload():
    """Test endpoint to verify PC3 sends correct payload"""
    data = request.get_json() or {}
    
    print("=== PC3 PAYLOAD TEST ===")
    print(f"Timestamp: {now_ist()}")
    print(f"Remote IP: {request.remote_addr}")
    print(f"client_id: {data.get('client_id')}")
    print(f"username: {data.get('username')}")
    print(f"kite_id: {data.get('kite_id')}")
    print(f"kite_username: {data.get('kite_username')}")
    print(f"Full payload: {data}")
    
    return jsonify({
        "status": "success",
        "timestamp": now_ist().isoformat(),
        "remote_ip": request.remote_addr,
        "received": data
    }), 200

@app.route('/api/test', methods=['GET', 'POST'])
def test_endpoint():
    """Simple test endpoint for connectivity check"""
    return jsonify({
        "status": "success",
        "message": "PC2 Centralized Database Server is running!",
        "timestamp": now_ist().isoformat(),
        "server": f"{os.getenv('SERVER_HOST', '0.0.0.0')}:{os.getenv('PORT', '5004')}",
        "endpoints": {
            "signup": "/api/sync-signup",
            "session": "/api/sync-session",
            "trade_update": "/api/trade-update",
            "get_sessions": "/api/sessions/{client_id}"
        }
    }), 200

@app.route('/api/add-test-data/<client_id>')
@require_api_key
def add_test_data(client_id):
    """Add test session data for debugging"""
    try:
        client_id = normalize_client_id(client_id)
        conn = get_db()
        cur = conn.cursor()
        
        # Insert test session data
        cur.execute("""
            INSERT INTO user_session_data 
            (client_id, session_date, login_time, logout_time, kite_id, username, kite_username, mode, total_trades, net_pnl)
            VALUES (%s, CURRENT_DATE, CURRENT_TIMESTAMP - INTERVAL '2 hours', CURRENT_TIMESTAMP - INTERVAL '1 hour', 'DR4971', 'dP73HnSC', 'Ratan Kumar', 'PAPER', 5, 1500.00)
        """, (client_id,))
        
        conn.commit()
        return jsonify({"status": "success", "message": f"Test data added for {client_id}"})
    except Exception as e:
        return jsonify({"error": str(e)})

@app.route('/api/debug-data/<client_id>')
@require_api_key
def debug_data(client_id):
    """Debug endpoint to check what data exists for a client"""
    try:
        client_id = normalize_client_id(client_id)
        conn = get_db()
        cur = conn.cursor()
        
        # Check all data for this client
        cur.execute("SELECT * FROM user_session_data WHERE client_id = %s ORDER BY session_date DESC, login_time DESC", (client_id,))
        all_data = cur.fetchall()
        
        # Get column names
        columns = [desc[0] for desc in cur.description] if cur.description else []
        
        # Also check recent activity from all clients to see if PC3 is sending data
        cur.execute("SELECT client_id, COUNT(*) as sessions, MAX(login_time) as last_activity FROM user_session_data WHERE login_time >= CURRENT_DATE - INTERVAL '7 days' GROUP BY client_id ORDER BY last_activity DESC")
        recent_activity = cur.fetchall()
        
        return jsonify({
            "client_id": client_id,
            "total_rows": len(all_data),
            "columns": columns,
            "data": [dict(zip(columns, row)) for row in all_data] if all_data else [],
            "recent_activity": [dict(zip(['client_id', 'sessions', 'last_activity'], row)) for row in recent_activity]
        })
    except Exception as e:
        return jsonify({"error": str(e)})

@app.route('/api/verify-tables')
@require_api_key
def verify_tables():
    """Verify all tables exist and show their structure"""
    try:
        conn = get_db()
        cur = conn.cursor()
        
        result = {}
        
        # Check client_bot_signups table
        cur.execute("""
            SELECT column_name, data_type 
            FROM information_schema.columns 
            WHERE table_name = 'client_bot_signups'
            ORDER BY ordinal_position
        """)
        result['client_bot_signups'] = {
            'structure': cur.fetchall(),
            'exists': cur.rowcount > 0
        }
        
        if result['client_bot_signups']['exists']:
            cur.execute("SELECT COUNT(*) FROM client_bot_signups")
            result['client_bot_signups']['row_count'] = cur.fetchone()[0]
            
            cur.execute("SELECT * FROM client_bot_signups LIMIT 5")
            columns = [desc[0] for desc in cur.description]
            result['client_bot_signups']['sample_data'] = [dict(zip(columns, row)) for row in cur.fetchall()]
        
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)})

@app.route('/api/sessions/<client_id>')
@require_api_key
def get_sessions(client_id):
    """Get all sessions for a specific client"""
    try:
        client_id = normalize_client_id(client_id)
        conn = get_db()
        cur = conn.cursor()
        
        cur.execute("""
            SELECT session_date, login_time, logout_time, mode, 
                   total_trades, net_pnl
            FROM user_session_data
            WHERE client_id = %s
            ORDER BY session_date DESC, login_time DESC
        """, (client_id,))
        
        sessions = cur.fetchall()
        
        result = []
        for s in sessions:
            result.append({
                "session_date": s[0].strftime('%Y-%m-%d') if s[0] else None,
                "login_time": s[1].strftime('%H:%M:%S') if s[1] else None,
                "logout_time": s[2].strftime('%H:%M:%S') if s[2] else None,
                "mode": s[3],
                "trades": s[4] or 0,
                "net_pnl": float(s[5]) if s[5] else 0.0
            })
        
        return jsonify({"sessions": result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/delete/<client_id>', methods=['DELETE', 'GET', 'POST'])
@require_api_key
def delete_client(client_id):
    """Delete a client from master_bot_data and client_bot_signups"""
    try:
        client_id = normalize_client_id(client_id)
        conn = get_db()
        cur = conn.cursor()
        
        cur.execute("DELETE FROM master_bot_data WHERE client_id = %s", (client_id,))
        deleted_master = cur.rowcount
        
        cur.execute("DELETE FROM client_bot_signups WHERE client_id = %s", (client_id,))
        deleted_signup = cur.rowcount
        
        conn.commit()
        
        total_deleted = deleted_master + deleted_signup
        if total_deleted > 0:
            logger.info(json.dumps({
                "event": "delete_client",
                "client_id": client_id,
                "deleted_from_master": deleted_master,
                "deleted_from_signups": deleted_signup,
                "timestamp": now_ist().isoformat()
            }))
            return jsonify({"status": "success", "message": f"Client {client_id} deleted from {total_deleted} table(s)"}), 200
        else:
            logger.warning(f"Delete attempt for non-existent client: {client_id}")
            return jsonify({"status": "error", "message": "Client not found in any table"}), 404
            
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/delete-signup/<client_id>', methods=['DELETE', 'GET', 'POST'])
@require_api_key
def delete_signup(client_id):
    """Delete a client from client_bot_signups"""
    try:
        client_id = normalize_client_id(client_id)
        conn = get_db()
        cur = conn.cursor()
        
        cur.execute("DELETE FROM client_bot_signups WHERE client_id = %s", (client_id,))
        deleted = cur.rowcount
        
        conn.commit()
        
        if deleted > 0:
            logger.info(json.dumps({
                "event": "delete_signup",
                "client_id": client_id,
                "timestamp": now_ist().isoformat()
            }))
            return jsonify({"status": "success", "message": f"Signup {client_id} deleted"}), 200
        else:
            return jsonify({"status": "error", "message": "Signup not found"}), 404
            
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/backup-database', methods=['POST'])
@limiter.limit("5 per hour")
@require_api_key
def backup_database():
    """Manually trigger a database backup"""
    try:
        result = backup_manager.create_backup()
        if result['status'] in ('success', 'partial'):
            backup_manager.cleanup_old_backups()
            return jsonify(result), 200
        else:
            return jsonify(result), 500
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/api/backup-status', methods=['GET'])
@require_api_key
def backup_status():
    """Get backup status: last backup time, count, total size"""
    try:
        status = backup_manager.get_backup_status()
        return jsonify(status), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500



@app.errorhandler(404)
def not_found_error(error):
    return jsonify({'error': 'Endpoint not found'}), 404

@app.errorhandler(500)
def internal_error(error):
    return jsonify({'error': 'Internal server error'}), 500

@app.errorhandler(400)
def bad_request_error(error):
    return jsonify({'error': 'Bad request'}), 400

def auto_close_stale_sessions():
    """Auto-close sessions active for more than 30 seconds"""
    try:
        conn = psycopg2.connect(
            host=os.getenv('DB_HOST', 'localhost'),
            database=os.getenv('DB_NAME', 'trading_master_db'),
            user=os.getenv('DB_USER', 'postgres'),
            password=os.getenv('DB_PASSWORD'),
            port=os.getenv('DB_PORT', '5432')
        )
        cur = conn.cursor()
        
        cur.execute("""
            UPDATE user_session_data 
            SET logout_time = login_time + INTERVAL '12 hours'
            WHERE logout_time IS NULL 
            AND login_time < NOW() - INTERVAL '15 hours'
        """)
        
        closed_count = cur.rowcount
        if closed_count > 0:
            print(f"Auto-closed {closed_count} stale sessions")
            
        conn.commit()
        conn.close()
        
    except Exception as e:
        print(f"Auto-close error: {e}")
    

def run_auto_close_schedule():
    """Background thread runner for auto-close task"""
    while True:
        try:
            auto_close_stale_sessions()
        except Exception as e:
            print(f"Error in background task: {e}")
        time.sleep(10)

if __name__ == '__main__':
    # Only start auto-close in production, not in debug mode
    # Start background task in a dedicated daemon thread
    t = threading.Thread(target=run_auto_close_schedule)
    t.daemon = True
    t.start()
    app.run(host='0.0.0.0', port=5004, debug=False)  # Disable debug mode
