"""TCP client for talking to lua/mgba_bridge.lua running inside mGBA 0.10.x."""

import socket
import threading
import time
from typing import List, Optional, Tuple

# GBA key bitmasks matching mGBA's emu:setKeys()
KEY_BITS = {
    "A": 1 << 0,
    "B": 1 << 1,
    "SELECT": 1 << 2,
    "START": 1 << 3,
    "RIGHT": 1 << 4,
    "LEFT": 1 << 5,
    "UP": 1 << 6,
    "DOWN": 1 << 7,
    "R": 1 << 8,
    "L": 1 << 9,
}


class MGBAClient:
    """Thread-safe line-protocol TCP client to mGBA Lua bridge."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8765, timeout: float = 2.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> bool:
        with self._lock:
            self._close_locked()
            try:
                s = socket.create_connection((self.host, self.port), timeout=self.timeout)
                s.settimeout(self.timeout)
                self._sock = s
                self._buf = b""
                return True
            except OSError:
                self._sock = None
                return False

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._buf = b""

    def _send_cmd(self, cmd: str) -> str:
        with self._lock:
            if self._sock is None:
                raise ConnectionError("Not connected to mGBA bridge")
            try:
                self._sock.sendall((cmd + "\n").encode("ascii"))
                while b"\n" not in self._buf:
                    chunk = self._sock.recv(65536)
                    if not chunk:
                        raise ConnectionError("mGBA bridge closed connection")
                    self._buf += chunk
                line, self._buf = self._buf.split(b"\n", 1)
                return line.decode("ascii", errors="replace").strip()
            except OSError as exc:
                self._close_locked()
                raise ConnectionError(f"mGBA bridge I/O error: {exc}") from exc

    def ping(self) -> Optional[int]:
        try:
            resp = self._send_cmd("PING")
            if resp.startswith("PONG "):
                return int(resp.split()[1])
        except Exception:
            pass
        return None

    def status(self) -> Tuple[int, bool, int]:
        resp = self._send_cmd("STATUS")
        parts = resp.split()
        # FRAME <n> BUSY <0|1> QUEUE <n>
        if len(parts) >= 6 and parts[0] == "FRAME":
            return int(parts[1]), parts[3] == "1", int(parts[5])
        return 0, False, 0

    def read_bytes(self, addr: int, length: int) -> bytes:
        resp = self._send_cmd(f"READ 0x{addr:08X} {length}")
        if resp.startswith("HEX "):
            return bytes.fromhex(resp[4:])
        raise RuntimeError(f"mGBA READ failed: {resp}")

    def read_multi(self, regions: List[Tuple[int, int]]) -> List[bytes]:
        spec = ",".join(f"0x{addr:08X}:{length}" for addr, length in regions)
        resp = self._send_cmd(f"READMULTI {spec}")
        if resp.startswith("MULTI "):
            parts = resp[6:].split(",")
            return [bytes.fromhex(p) if p else b"" for p in parts]
        raise RuntimeError(f"mGBA READMULTI failed: {resp}")

    def press_keys(self, keys: List[str], hold_frames: int = 8, release_frames: int = 8) -> None:
        mask = 0
        for k in keys:
            mask |= KEY_BITS.get(k.upper(), 0)
        self._send_cmd(f"KEYS {mask} {hold_frames} {release_frames}")

    def press_button(self, button: str, hold_frames: int = 8, release_frames: int = 10, run: bool = False) -> None:
        keys = [button.upper()]
        if run and button.upper() in ("UP", "DOWN", "LEFT", "RIGHT"):
            keys.append("B")
        self.press_keys(keys, hold_frames=hold_frames, release_frames=release_frames)

    def clear_keys(self) -> None:
        self._send_cmd("CLEARKEYS")

    def wait_until_idle(self, max_wait_sec: float = 5.0) -> None:
        deadline = time.time() + max_wait_sec
        while time.time() < deadline:
            _, busy, _ = self.status()
            if not busy:
                return
            time.sleep(0.05)

    def screenshot(self, output_path: str) -> bool:
        resp = self._send_cmd(f"SCREENSHOT {output_path}")
        return resp == "OK"

    def save_state(self, output_path: str) -> bool:
        resp = self._send_cmd(f"SAVESTATE {output_path}")
        return resp == "OK"

    def load_state(self, input_path: str) -> bool:
        resp = self._send_cmd(f"LOADSTATE {input_path}")
        return resp == "OK"
