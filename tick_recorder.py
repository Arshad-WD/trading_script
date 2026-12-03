"""
tick_recorder.py
────────────────
Thread-safe, buffered live tick & Level-2 DOM recorder.
Persists incoming WebSocket ticks to daily JSONL files in `logs/ticks/`
so historical replay and future Indian F&O backtests can use true
recorded tick-by-tick footprints instead of OHLCV approximations.
"""

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional


TICKS_DIR = Path(__file__).parent / "logs" / "ticks"


class TickRecorder:
    """Buffered, thread-safe JSONL tick writer."""

    def __init__(self, base_dir: Optional[Path] = None, flush_every: int = 50):
        self.base_dir = Path(base_dir) if base_dir else TICKS_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.flush_every = flush_every
        self._lock = threading.Lock()
        self._buffers: Dict[str, List[str]] = {}

    def record(
        self,
        symbol: str,
        timestamp: datetime,
        price: float,
        inc_vol: float,
        side: str,
        oi: int = 0,
        dom_imbalance: float = 1.0,
    ) -> None:
        """Appends a compact tick record to the per-symbol daily buffer."""
        if price <= 0:
            return
        sym = symbol.upper().replace(":", "_")
        date_str = timestamp.strftime("%Y%m%d")
        key = f"{sym}_{date_str}"
        line = json.dumps({
            "ts": timestamp.isoformat(),
            "p": round(float(price), 2),
            "v": float(inc_vol),
            "s": side,
            "oi": int(oi or 0),
            "dom": round(float(dom_imbalance), 2),
        }, separators=(",", ":"))

        with self._lock:
            buf = self._buffers.setdefault(key, [])
            buf.append(line)
            if len(buf) >= self.flush_every:
                self._flush_key(key)

    def flush(self) -> None:
        """Flushes all buffered ticks to disk."""
        with self._lock:
            for key in list(self._buffers.keys()):
                self._flush_key(key)

    def _flush_key(self, key: str) -> None:
        lines = self._buffers.get(key)
        if not lines:
            return
        out_path = self.base_dir / f"{key}.jsonl"
        with open(out_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        self._buffers[key] = []
