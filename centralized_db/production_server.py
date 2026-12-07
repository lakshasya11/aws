from waitress import serve
from app import app, run_auto_close_schedule
import os
import threading
import socket

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "0.0.0.0"

if __name__ == '__main__':
    host = '0.0.0.0'
    port = int(os.getenv('PORT', 5004))
    threads = int(os.getenv('WAITRESS_THREADS', 8))
    local_ip = get_local_ip()

    # Start background auto-close thread (same as app.py __main__)
    t = threading.Thread(target=run_auto_close_schedule)
    t.daemon = True
    t.start()

    print("=" * 70)
    print("PRODUCTION SERVER STARTING")
    print("=" * 70)
    print(f"Server:  Waitress (Production-grade WSGI)")
    print(f"Host:    {host}")
    print(f"Port:    {port}")
    print(f"Threads: {threads}")
    print(f"URL:     http://{local_ip}:{port}")
    print("=" * 70)
    print("\nPress Ctrl+C to stop the server\n")

    serve(app, host=host, port=port, threads=threads)
