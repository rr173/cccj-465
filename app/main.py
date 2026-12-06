# -*- coding: utf-8 -*-
"""命令行启动：python -m app.main [db_path] [host] [port]"""
import sys

from .server import serve

if __name__ == "__main__":
    db_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/orienteering.db"
    host = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 8080
    serve(db_path, host, port)
