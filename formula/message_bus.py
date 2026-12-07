"""可插拔实时消息总线直连管理器（支持 MQTT / Redis PubSub / Kafka，按需加载可选驱动）。"""

from __future__ import annotations

import importlib.util
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .engine import FormulaEngine

SUPPORTED_PROTOCOLS = ("mqtt", "redis", "kafka")

DEFAULT_BUS_CONFIG: dict[str, Any] = {
    "protocol": "mqtt",
    "enabled": False,
    "auto_start": False,
    "cascade": True,
    "write_back": True,
    "mqtt": {
        "host": "127.0.0.1",
        "port": 1883,
        "topic": "formula/events/#",
        "username": "",
        "password": "",
        "client_id": "formula-studio-sub",
        "qos": 0,
    },
    "redis": {
        "host": "127.0.0.1",
        "port": 6379,
        "db": 0,
        "password": "",
        "channel": "formula:events",
    },
    "kafka": {
        "bootstrap_servers": "127.0.0.1:9092",
        "topic": "formula-events",
        "group_id": "formula-studio-group",
    },
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def detect_bus_drivers() -> dict[str, dict[str, Any]]:
    """探测本机已安装的可选消息总线客户端驱动。"""
    specs = {
        "mqtt": ("paho.mqtt.client", "pip install paho-mqtt"),
        "redis": ("redis", "pip install redis"),
        "kafka": ("kafka", "pip install kafka-python"),
    }
    out: dict[str, dict[str, Any]] = {}
    for proto, (mod_name, install_hint) in specs.items():
        try:
            installed = importlib.util.find_spec(mod_name) is not None
        except (ModuleNotFoundError, ValueError):
            installed = False
        out[proto] = {
            "installed": installed,
            "module": mod_name,
            "install_hint": install_hint,
        }
    return out


def parse_bus_payload(raw: str | bytes | dict[str, Any]) -> dict[str, Any]:
    """将总线消息体统一解析为 trigger_by_events 参数字典。"""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace").strip()
        data = json.loads(text)
    elif isinstance(raw, str):
        data = json.loads(raw.strip())
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError("消息负载必须为 JSON 对象")

    if not isinstance(data, dict):
        raise ValueError("消息负载必须为 JSON 对象")

    points: list[dict[str, Any]] = []
    formula_codes: list[str] = []

    if isinstance(data.get("points"), list):
        for p in data["points"]:
            if isinstance(p, dict):
                points.append(p)
    # 兼容简写单点格式：{"db_path": ..., "table_name": ..., "pk": ..., "column_name": ...}
    if any(k in data for k in ("db_path", "table_name", "column_name")):
        points.append(
            {
                "db_path": data.get("db_path", ""),
                "table_name": data.get("table_name", ""),
                "pk": data.get("pk") if isinstance(data.get("pk"), dict) else {},
                "column_name": data.get("column_name", ""),
            }
        )

    if isinstance(data.get("formula_codes"), list):
        formula_codes.extend(str(c).strip() for c in data["formula_codes"] if str(c).strip())
    if data.get("code"):
        formula_codes.append(str(data["code"]).strip())

    if not points and not formula_codes:
        raise ValueError("消息中未包含 points/db_path/table_name 或 formula_codes/code")

    return {
        "points": points,
        "formula_codes": list(dict.fromkeys(formula_codes)),
        "cascade": data.get("cascade"),
        "write_back": data.get("write_back"),
        "only_trigger_type": bool(data.get("only_trigger_type", False)),
    }


def _deep_merge_config(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    merged = json.loads(json.dumps(base))
    for k, v in (patch or {}).items():
        if k in ("mqtt", "redis", "kafka") and isinstance(v, dict):
            merged[k].update(v)
        elif k in merged:
            merged[k] = v
    proto = str(merged.get("protocol") or "mqtt").lower()
    merged["protocol"] = proto if proto in SUPPORTED_PROTOCOLS else "mqtt"
    return merged


class MessageBusManager:
    """管理 MQTT / Redis / Kafka 直连消费线程及消息触发统计。"""

    def __init__(self, engine: FormulaEngine) -> None:
        self.engine = engine
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._connected = False
        self._active_protocol: str | None = None
        self._received_count = 0
        self._triggered_count = 0
        self._error_count = 0
        self._last_message_at: str | None = None
        self._last_error = ""
        self._config = self._load_config()

    def _load_config(self) -> dict[str, Any]:
        raw = self.engine.store.get_setting("message_bus_config")
        if not raw:
            return json.loads(json.dumps(DEFAULT_BUS_CONFIG))
        try:
            parsed = json.loads(raw)
            return _deep_merge_config(DEFAULT_BUS_CONFIG, parsed)
        except Exception:
            return json.loads(json.dumps(DEFAULT_BUS_CONFIG))

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._config))

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._config = _deep_merge_config(self._config, patch)
            self.engine.store.set_setting(
                "message_bus_config", json.dumps(self._config, ensure_ascii=False)
            )
            self.engine.store.bump_revision()
            return self.status()

    def handle_incoming_message(
        self,
        raw: str | bytes | dict[str, Any],
        *,
        protocol: str | None = None,
        write_back_override: bool | None = None,
    ) -> dict[str, Any]:
        """解析并执行一条来自消息总线（或模拟注入）的实时事件消息。"""
        cfg = self.get_config()
        proto = (protocol or cfg["protocol"] or "mqtt").lower()
        parsed = parse_bus_payload(raw)
        cascade = cfg["cascade"] if parsed["cascade"] is None else bool(parsed["cascade"])
        if write_back_override is not None:
            write_back = write_back_override
        elif parsed["write_back"] is not None:
            write_back = bool(parsed["write_back"])
        else:
            write_back = bool(cfg["write_back"])

        evt = self.engine.trigger_by_events(
            points=parsed["points"],
            formula_codes=parsed["formula_codes"],
            source=f"bus:{proto}",
            cascade=cascade,
            write_back=write_back,
            only_enabled=True,
            only_trigger_type=parsed["only_trigger_type"],
        )
        with self._lock:
            self._received_count += 1
            if evt["total"] > 0:
                self._triggered_count += 1
            self._last_message_at = _now_iso()
            self._last_error = ""
        return evt

    def start(self, *, protocol: str | None = None) -> dict[str, Any]:
        """启动选定协议的后台直连消费线程（若缺少驱动则直接抛出清晰安装指引）。"""
        with self._lock:
            if protocol:
                p = protocol.lower()
                if p not in SUPPORTED_PROTOCOLS:
                    raise ValueError(f"不支持的消息总线协议: {protocol}")
                self._config["protocol"] = p
            proto = self._config["protocol"]
            drivers = detect_bus_drivers()
            if not drivers[proto]["installed"]:
                hint = drivers[proto]["install_hint"]
                raise RuntimeError(f"本机尚未安装 {proto.upper()} 客户端驱动，请先执行: {hint}")

            if self._running:
                self.stop()

            self._stop_event.clear()
            self._running = True
            self._connected = False
            self._active_protocol = proto
            self._last_error = ""
            self._config["enabled"] = True
            self.engine.store.set_setting(
                "message_bus_config", json.dumps(self._config, ensure_ascii=False)
            )
            self._thread = threading.Thread(
                target=self._run_worker, args=(proto,), name=f"formula-bus-{proto}", daemon=True
            )
            self._thread.start()
            self.engine.store.bump_revision()
            return self.status()

    def stop(self, timeout: float = 3.0) -> dict[str, Any]:
        """停止后台消息总线消费线程。"""
        with self._lock:
            self._running = False
            self._connected = False
            self._stop_event.set()
            self._config["enabled"] = False
            self.engine.store.set_setting(
                "message_bus_config", json.dumps(self._config, ensure_ascii=False)
            )
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self.engine.store.bump_revision()
        return self.status()

    def _run_worker(self, proto: str) -> None:
        while not self._stop_event.is_set():
            try:
                if proto == "mqtt":
                    self._consume_mqtt()
                elif proto == "redis":
                    self._consume_redis()
                elif proto == "kafka":
                    self._consume_kafka()
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._error_count += 1
                    self._last_error = str(exc)
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled(f"formula:bus:{proto}", "ERROR", "message_bus", "worker_error", f"消息总线 {proto.upper()} 消费线程异常", cooldown_sec=60.0, exc=exc)
                self._stop_event.wait(3.0)

    def _consume_mqtt(self) -> None:
        import paho.mqtt.client as mqtt  # type: ignore[import-not-found]

        cfg = self.get_config()["mqtt"]
        client = mqtt.Client(client_id=cfg.get("client_id") or "formula-studio-sub")
        if cfg.get("username"):
            client.username_pw_set(cfg["username"], cfg.get("password") or None)

        def on_connect(_cli, _ud, _flags, rc):
            if rc == 0:
                with self._lock:
                    self._connected = True
                    self._last_error = ""
                _cli.subscribe(cfg.get("topic") or "formula/events/#", qos=int(cfg.get("qos") or 0))
            else:
                with self._lock:
                    self._connected = False
                    self._last_error = f"MQTT 连接失败 rc={rc}"
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled(f"formula:mqtt:rc:{rc}", "ERROR", "message_bus", "mqtt_connect_rejected", f"MQTT 连接被拒绝 rc={rc}", cooldown_sec=60.0)

        def on_message(_cli, _ud, msg):
            try:
                self.handle_incoming_message(msg.payload, protocol="mqtt")
            except Exception as exc:
                with self._lock:
                    self._error_count += 1
                    self._last_error = str(exc)
                from .runtime_log import get_runtime_logger
                rlog = get_runtime_logger()
                if rlog is not None:
                    rlog.log_throttled("formula:mqtt:msg", "WARNING", "message_bus", "mqtt_message_failed", "MQTT 消息解析或触发失败", cooldown_sec=60.0, exc=exc)

        client.on_connect = on_connect
        client.on_message = on_message
        client.connect(cfg.get("host") or "127.0.0.1", int(cfg.get("port") or 1883), keepalive=30)
        client.loop_start()
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.5)
        finally:
            client.loop_stop()
            try:
                client.disconnect()
            except Exception:
                pass

    def _consume_redis(self) -> None:
        import redis  # type: ignore[import-not-found]

        cfg = self.get_config()["redis"]
        client = redis.Redis(
            host=cfg.get("host") or "127.0.0.1",
            port=int(cfg.get("port") or 6379),
            db=int(cfg.get("db") or 0),
            password=cfg.get("password") or None,
            decode_responses=True,
            socket_timeout=2.0,
        )
        pubsub = client.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(cfg.get("channel") or "formula:events")
        with self._lock:
            self._connected = True
            self._last_error = ""
        try:
            while not self._stop_event.is_set():
                msg = pubsub.get_message(timeout=0.5)
                if msg and msg.get("type") == "message":
                    try:
                        self.handle_incoming_message(msg["data"], protocol="redis")
                    except Exception as exc:
                        with self._lock:
                            self._error_count += 1
                            self._last_error = str(exc)
                        from .runtime_log import get_runtime_logger
                        rlog = get_runtime_logger()
                        if rlog is not None:
                            rlog.log_throttled("formula:redis:msg", "WARNING", "message_bus", "redis_message_failed", "Redis 消息解析或触发失败", cooldown_sec=60.0, exc=exc)
        finally:
            try:
                pubsub.close()
                client.close()
            except Exception:
                pass

    def _consume_kafka(self) -> None:
        from kafka import KafkaConsumer  # type: ignore[import-not-found]

        cfg = self.get_config()["kafka"]
        servers = [s.strip() for s in str(cfg.get("bootstrap_servers") or "127.0.0.1:9092").split(",") if s.strip()]
        consumer = KafkaConsumer(
            cfg.get("topic") or "formula-events",
            bootstrap_servers=servers,
            group_id=cfg.get("group_id") or "formula-studio-group",
            auto_offset_reset="latest",
            consumer_timeout_ms=500,
        )
        with self._lock:
            self._connected = True
            self._last_error = ""
        try:
            while not self._stop_event.is_set():
                records = consumer.poll(timeout_ms=500)
                for _tp, msgs in records.items():
                    for msg in msgs:
                        try:
                            self.handle_incoming_message(msg.value, protocol="kafka")
                        except Exception as exc:
                            with self._lock:
                                self._error_count += 1
                                self._last_error = str(exc)
                            from .runtime_log import get_runtime_logger
                            rlog = get_runtime_logger()
                            if rlog is not None:
                                rlog.log_throttled("formula:kafka:msg", "WARNING", "message_bus", "kafka_message_failed", "Kafka 消息解析或触发失败", cooldown_sec=60.0, exc=exc)
                time.sleep(0.05)
        finally:
            try:
                consumer.close()
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "connected": self._connected,
                "active_protocol": self._active_protocol,
                "received_count": self._received_count,
                "triggered_count": self._triggered_count,
                "error_count": self._error_count,
                "last_message_at": self._last_message_at,
                "last_error": self._last_error,
                "config": json.loads(json.dumps(self._config)),
                "drivers": detect_bus_drivers(),
            }
