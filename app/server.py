# -*- coding: utf-8 -*-
"""HTTP 后端（仅标准库：http.server + sqlite3 + json）。

本地入口（默认 http://127.0.0.1:8080）：
  GET  /api/health
  POST /api/participants        {"name": "..."}
  POST /api/devices             {"device_key","name","drift_num","drift_den"}
  POST /api/calibrations        {"device_key","local_time","low","high"}
  POST /api/controls            {"code","name","kind":"checkpoint|alternate"}
  POST /api/routes              {"name","version","sequence":[control_code...]}
  POST /api/diversions          {"route_name","effect_time","grace"}
  POST /api/receipts            多设备证据/补证/替换（见下）
  POST /api/adjudicate          {"pid","route_name"} 裁定并签认
  GET  /api/verdict?pid=&route_name=
  GET  /api/certifications?pid=&route_name=
  GET  /api/visits?pid=
  GET  /api/state               全量只读快照（便于重放核对）

receipts 报文：
  {"participant": 名称或pid, "receipts":[
     {"device_key","local_time","control_code","visit_no","source_key",
      "replaces": 可选，被替换的旧 source_key}]}
- 同 (participant, source_key) 重复上报是幂等的，不会产生新到访；
- replaces 必须由同一设备责任人（device_key 相同）提交，旧记录立即退出
  当前计算（is_current=0）；其余补证与现有事实同时约束。

并发：所有写操作与裁定在应用层同一把全局锁内串行，
因此“补证”和“确认”并发时仍按同一套裁定规则给出确定结果。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .db import Database
from .adjudication import adjudicate_participant, reconcile_certifications


class Api:
    def __init__(self, db: Database):
        self.db = db
        self.global_lock = threading.RLock()

    # ------------------------------------------------------------------ #
    # 小工具
    # ------------------------------------------------------------------ #
    def _one(self, sql, args=()):
        row = self.db.conn.execute(sql, args).fetchone()
        if row is None:
            raise LookupError("not_found")
        return row

    def _resolve_participant(self, token) -> int:
        if isinstance(token, int) or (isinstance(token, str) and token.isdigit()):
            return self._one("SELECT pid FROM participant WHERE pid=?",
                             (int(token),))["pid"]
        return self._one("SELECT pid FROM participant WHERE name=?",
                         (token,))["pid"]

    def _device_id(self, key: str) -> int:
        return self._one("SELECT id FROM device WHERE device_key=?",
                         (key,))["id"]

    def _control_id(self, code: str) -> int:
        return self._one("SELECT id FROM control WHERE code=?",
                         (code,))["id"]

    # ------------------------------------------------------------------ #
    # 各入口
    # ------------------------------------------------------------------ #
    def create_participant(self, body: dict) -> dict:
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO participant(name) VALUES (?)", (body["name"],))
            self.db.commit()
            return {"pid": cur.lastrowid, "name": body["name"]}

    def create_device(self, body: dict) -> dict:
        num = int(body.get("drift_num", 0))
        den = int(body.get("drift_den", 1))
        if den <= 0 or num < 0:
            raise ValueError("drift_num>=0 且 drift_den>0")
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO device(device_key,name,drift_num,drift_den)"
                " VALUES (?,?,?,?)",
                (body["device_key"], body["name"], num, den))
            self.db.commit()
            return {"device_id": cur.lastrowid, **body,
                    "drift_num": num, "drift_den": den}

    def add_calibration(self, body: dict) -> dict:
        with self.global_lock:
            did = self._device_id(body["device_key"])
            low, high = int(body["low"]), int(body["high"])
            if low > high:
                raise ValueError("low > high")
            cur = self.db.conn.execute(
                "INSERT INTO calibration(device_id,local_time,low,high)"
                " VALUES (?,?,?,?)",
                (did, int(body["local_time"]), low, high))
            self.db.commit()
            return {"calibration_id": cur.lastrowid, **body}

    def create_control(self, body: dict) -> dict:
        if body["kind"] not in ("checkpoint", "alternate"):
            raise ValueError("kind 必须是 checkpoint 或 alternate")
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO control(code,name,kind) VALUES (?,?,?)",
                (body["code"], body["name"], body["kind"]))
            self.db.commit()
            return {"control_id": cur.lastrowid, **body}

    def create_route(self, body: dict) -> dict:
        with self.global_lock:
            seq = body["sequence"]
            for pos, code in enumerate(seq):
                cid = self._control_id(code)
                self.db.conn.execute(
                    "INSERT INTO route(name,version,position,control_id)"
                    " VALUES (?,?,?,?)",
                    (body["name"], body["version"], pos, cid))
            self.db.commit()
            return {"name": body["name"], "version": body["version"],
                    "sequence": seq}

    def set_diversion(self, body: dict) -> dict:
        with self.global_lock:
            # 校验路线存在
            self._one("SELECT DISTINCT name FROM route WHERE name=?",
                      (body["route_name"],))
            self.db.conn.execute(
                "INSERT INTO diversion(route_name,effect_time,grace)"
                " VALUES (?,?,?)"
                " ON CONFLICT(route_name) DO UPDATE SET"
                " effect_time=excluded.effect_time, grace=excluded.grace",
                (body["route_name"], int(body["effect_time"]),
                 int(body.get("grace", 0))))
            self.db.commit()
            return body

    def submit_receipts(self, body: dict) -> dict:
        pid = self._resolve_participant(body["participant"])
        receipts = body["receipts"]
        accepted, replaced, duplicates = [], [], []
        with self.global_lock:
            for rc in receipts:
                did = self._device_id(rc["device_key"])
                cid = self._control_id(rc["control_code"])
                lt = int(rc["local_time"])
                vno = int(rc["visit_no"])
                skey = rc["source_key"]
                replaced_id = None

                # 明确替换：仅同一设备责任人可替换同一来源记录
                if rc.get("replaces"):
                    old = self.db.conn.execute(
                        "SELECT * FROM receipt WHERE participant_id=? AND source_key=?",
                        (pid, rc["replaces"])).fetchone()
                    if old is None:
                        raise LookupError(
                            f"replaces target not found: {rc['replaces']}")
                    if old["device_id"] != did:
                        raise PermissionError(
                            "只有同一设备责任人可以替换其来源记录")
                    replaced_id = old["id"]
                    self.db.conn.execute(
                        "UPDATE receipt SET is_current=0 WHERE id=?",
                        (replaced_id,))
                    # 被替换记录若占着同 source_key 唯一约束，先让出键名
                    if old["source_key"] == skey:
                        self.db.conn.execute(
                            "UPDATE receipt SET source_key=source_key||'#retired-'||id"
                            " WHERE id=?", (replaced_id,))
                    replaced.append({"source_key": rc["replaces"],
                                     "receipt_id": replaced_id})

                existing = self.db.conn.execute(
                    "SELECT id FROM receipt WHERE participant_id=? AND source_key=?",
                    (pid, skey)).fetchone()
                if existing is not None:
                    # 重复上报：幂等，不产生新到访、不改替换状态
                    duplicates.append({"source_key": skey,
                                       "receipt_id": existing["id"]})
                    continue

                cur = self.db.conn.execute(
                    """INSERT INTO receipt
                       (participant_id,device_id,local_time,control_id,
                        visit_no,source_key,replaced_by)
                       VALUES (?,?,?,?,?,?,?)""",
                    (pid, did, lt, cid, vno, skey, replaced_id))
                accepted.append({"source_key": skey,
                                 "receipt_id": cur.lastrowid,
                                 "visit_no": vno,
                                 "control_code": rc["control_code"]})
            self.db.commit()
            return {"pid": pid, "accepted": accepted,
                    "replaced": replaced, "duplicates": duplicates}

    def adjudicate(self, body: dict) -> dict:
        pid = self._resolve_participant(body["pid"])
        route_name = body["route_name"]
        with self.global_lock:
            verdict = adjudicate_participant(self.db.conn, pid, route_name)
            if not verdict["ok"]:
                return verdict
            actions = reconcile_certifications(
                self.db.conn, pid, route_name, verdict)
            self.db.commit()
            return self._public_verdict(verdict, actions)

    def verdict(self, pid_tok, route_name) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            verdict = adjudicate_participant(self.db.conn, pid, route_name)
            if not verdict["ok"]:
                return verdict
            return self._public_verdict(verdict, actions=None)

    def certifications(self, pid_tok, route_name=None) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            sql = "SELECT * FROM certification WHERE participant_id=?"
            args: list = [pid]
            if route_name:
                sql += " AND route_name=?"
                args.append(route_name)
            sql += " ORDER BY route_name, seg_index"
            rows = [dict(r) for r in self.db.conn.execute(sql, args).fetchall()]
            return {"pid": pid, "certifications": rows}

    def visits(self, pid_tok) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            rows = self.db.conn.execute(
                """SELECT visit_no, c.code AS control_code,
                          GROUP_CONCAT(r.id) AS receipt_ids
                   FROM receipt r JOIN control c ON c.id=r.control_id
                   WHERE participant_id=? AND is_current=1
                   GROUP BY visit_no, c.code ORDER BY visit_no""",
                (pid,)).fetchall()
            return {"pid": pid, "visits": [dict(r) for r in rows]}

    def state(self) -> dict:
        def rows(table):
            return [dict(r) for r in self.db.conn.execute(
                f"SELECT * FROM {table}").fetchall()]
        with self.global_lock:
            return {t: rows(t) for t in (
                "participant", "device", "calibration", "control", "route",
                "diversion", "receipt", "certification")}

    @staticmethod
    def _public_verdict(verdict: dict, actions) -> dict:
        out = {k: v for k, v in verdict.items() if not k.startswith("_")}
        if actions is not None:
            out["certification_actions"] = actions
        return out


class Handler(BaseHTTPRequestHandler):
    server_version = "OrienteeringBackend/1.0"

    def _send(self, code: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        api: Api = self.server.api  # type: ignore[attr-defined]
        try:
            if parsed.path == "/api/health":
                self._send(200, {"status": "ok"})
            elif parsed.path == "/api/verdict":
                self._send(200, api.verdict(q["pid"], q["route_name"]))
            elif parsed.path == "/api/certifications":
                self._send(200, api.certifications(
                    q["pid"], q.get("route_name")))
            elif parsed.path == "/api/visits":
                self._send(200, api.visits(q["pid"]))
            elif parsed.path == "/api/state":
                self._send(200, api.state())
            else:
                self._send(404, {"error": "unknown_endpoint",
                                 "path": parsed.path})
        except LookupError as exc:
            self._send(404, {"error": str(exc)})
        except Exception as exc:  # 防御性兜底
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        api: Api = self.server.api  # type: ignore[attr-defined]
        routes = {
            "/api/participants": api.create_participant,
            "/api/devices": api.create_device,
            "/api/calibrations": api.add_calibration,
            "/api/controls": api.create_control,
            "/api/routes": api.create_route,
            "/api/diversions": api.set_diversion,
            "/api/receipts": api.submit_receipts,
            "/api/adjudicate": api.adjudicate,
        }
        handler = routes.get(parsed.path)
        if handler is None:
            self._send(404, {"error": "unknown_endpoint", "path": parsed.path})
            return
        try:
            body = self._body()
            self._send(200, handler(body))
        except LookupError as exc:
            self._send(404, {"error": str(exc)})
        except PermissionError as exc:
            self._send(403, {"error": str(exc)})
        except (ValueError, KeyError, TypeError) as exc:
            self._send(400, {"error": f"{type(exc).__name__}: {exc}"})
        except Exception as exc:
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def log_message(self, fmt, *args) -> None:  # 精简日志
        import sys
        sys.stderr.write("[http] " + fmt % args + "\n")


def serve(db_path: str, host: str = "127.0.0.1", port: int = 8080) -> None:
    db = Database(db_path)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.api = Api(db)  # type: ignore[attr-defined]
    print(f"backend listening on http://{host}:{port} (db={db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        db.close()
