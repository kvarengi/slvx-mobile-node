#!/usr/bin/env python3
"""
SLVX Mobile Light Node — pure Python 3 stdlib (zero pip dependencies).

Runs on Android (Termux), Linux, and macOS:
- ON-CHAIN mode (default): loads real Arbitrum One SLVXPool candles & DEX trades
  from seed_candles.json and polls live public Arbitrum One RPC (reserveETH / reserveSLVX)
  with zero external libraries.
- SIM mode: local Nash x Shannon isolated contour with Winner-Becomes-Keeper relay
  and sticky auto-bet (auto_repeat).
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import random
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import urllib.request

NODE_DIR = Path(__file__).resolve().parent
SEED_FILE = NODE_DIR / "seed_candles.json"
STATE_FILE = NODE_DIR / "node_state.json"
UI_FILE = NODE_DIR / "ui.html"

POOL_ADDRESS = "0x5E2dC7B0f51871024D419d00BB8c2CFc512a1f10"
TOKEN_ADDRESS = "0x4B534D7ad1a29d3B0e9B6327Be8D48dCf74643Fb"
RPC_URLS = [
    "https://arb1.arbitrum.io/rpc",
    "https://arbitrum-one-rpc.publicnode.com",
]
SEL_RESERVE_SLVX = "0xba511f2d"
SEL_RESERVE_ETH = "0x100af203"
SEL_BALANCE_OF = "0x70a08231"
ARB_BLOCK_MS = 250


def angle_to_pct(angle_deg: float) -> float:
    c = max(-45.0, min(45.0, float(angle_deg)))
    return round((c / 45.0) * 5.0, 3)


def _rpc_call(method: str, params: list, timeout: float = 4.0) -> Optional[Any]:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    for url in RPC_URLS:
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "SLVX-Light-Node/1.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if "result" in data and data["result"] is not None:
                    return data["result"]
        except Exception:
            continue
    return None


def _eth_call_uint256(to: str, selector: str) -> Optional[int]:
    res = _rpc_call("eth_call", [{"to": to, "data": selector}, "latest"])
    if isinstance(res, str) and res.startswith("0x") and len(res) >= 66:
        try:
            return int(res, 16)
        except Exception:
            return None
    return None


def _eth_get_balance(address: str) -> Optional[float]:
    res = _rpc_call("eth_getBalance", [address, "latest"])
    if isinstance(res, str) and res.startswith("0x"):
        try:
            return int(res, 16) / 1e18
        except Exception:
            return None
    return None


def _erc20_balance(token: str, address: str) -> Optional[float]:
    clean = address.lower().replace("0x", "").rjust(64, "0")
    val = _eth_call_uint256(token, SEL_BALANCE_OF + clean)
    return (val / 1e18) if val is not None else None


def _gen_local_address(seed_str: str) -> str:
    import hashlib
    h = hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:40]
    return "0x" + h


class SLVXMobileNode:
    """Lightweight SLVX node serving real Arbitrum One candles + local keeper relay."""

    def __init__(self, mode: str = "onchain") -> None:
        self._lock = threading.RLock()
        self.mode = mode if mode in ("onchain", "sim") else "onchain"
        self.user_angle_deg = 12.0
        self.auto_repeat = True
        self.rpc_connected = False
        self.rpc_block = 0
        self.rpc_last_sync = 0.0
        self.pool = POOL_ADDRESS

        # On-chain candles
        self.onchain_candles: List[Dict[str, Any]] = []
        self._load_seed_candles()

        # Local sim contour (for offline / interactive round testing)
        self.rng = random.Random(1337)
        self.sim_round = 1
        self.keeper_name = "YOU"
        self.keeper_is_you = True
        self.vault_slvx = 1000.0
        self.vault_pnl = 0.0
        self.vault_wins = 1
        self.login = ""
        self.wallet_address = ""
        self.onchain_eth = 0.0
        self.onchain_slvx = 0.0
        self.onboarded = False
        self.sim_candles: List[Dict[str, Any]] = []
        self._init_sim_from_onchain()
        self._load_user_prefs()

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._rpc_loop, daemon=True)
        self._thread.start()

    def _load_seed_candles(self) -> None:
        if not SEED_FILE.exists():
            return
        try:
            raw = json.loads(SEED_FILE.read_text(encoding="utf-8"))
            self.pool = str(raw.get("pool") or POOL_ADDRESS)
            items = raw.get("candles") or []
            l2s = [int(c.get("l2_block") or 0) for c in items if int(c.get("l2_block") or 0) > 0]
            max_l2 = max(l2s) if l2s else 0
            now_ms = int(time.time() * 1000)
            out: List[Dict[str, Any]] = []
            prev_t = 0
            for idx, c in enumerate(items):
                close = float(c.get("close") or 0.0)
                if close <= 0:
                    continue
                l2 = int(c.get("l2_block") or 0)
                t_ms = now_ms + (l2 - max_l2) * ARB_BLOCK_MS if (l2 > 0 and max_l2 > 0) else now_ms - (len(items) - idx) * 60000
                if t_ms <= prev_t:
                    t_ms = prev_t + 1000
                prev_t = t_ms
                o = float(c.get("open") or close)
                h = max(float(c.get("high") or close), o, close)
                l = min(float(c.get("low") or close), o, close)
                fair = float(c.get("fair") or 0.0)
                if fair <= 0 or fair / close > 2.0 or fair / close < 0.5:
                    fair = close
                trade = None
                if c.get("is_dex_trade") and c.get("trade_side"):
                    side = "buy" if str(c.get("trade_side")).startswith("BUY") else "sell"
                    trade = {
                        "t": t_ms,
                        "side": side,
                        "eth": abs(float(c.get("trade_eth") or 0.0)),
                        "slvx": abs(float(c.get("trade_slvx") or 0.0)),
                        "price": close,
                        "tx": c.get("tx_hash"),
                    }
                out.append({
                    "t": t_ms,
                    "round": int(c.get("block") or (idx + 1)),
                    "l2_block": l2,
                    "o": o,
                    "h": h,
                    "l": l,
                    "c": close,
                    "fair": fair,
                    "phi": round(float(c.get("phi_sl") or 1.6), 3),
                    "nash": round(float(c.get("nash_stability") or 0.96), 3),
                    "vol": trade["eth"] if trade else 0.0,
                    "trade": trade,
                    "onchain": True,
                })
            self.onchain_candles = out
        except Exception:
            self.onchain_candles = []

    def _init_sim_from_onchain(self) -> None:
        if self.onchain_candles:
            self.sim_candles = [dict(c, onchain=False) for c in self.onchain_candles[-180:]]
            self.sim_round = int(self.sim_candles[-1]["round"])
        else:
            now_ms = int(time.time() * 1000)
            p = 3.85e-5
            for i in range(120):
                o = p
                p *= math.exp(self.rng.gauss(0.0, 0.004))
                self.sim_candles.append({
                    "t": now_ms - (120 - i) * 60000,
                    "round": i + 1,
                    "o": o, "h": max(o, p) * 1.001, "l": min(o, p) * 0.999, "c": p,
                    "fair": p * 1.003, "phi": 2.1, "nash": 0.96, "vol": 0.0, "trade": None, "onchain": False,
                })
            self.sim_round = 120

    def _load_user_prefs(self) -> None:
        if not STATE_FILE.exists():
            return
        try:
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            self.user_angle_deg = float(d.get("user_angle_deg", self.user_angle_deg))
            self.auto_repeat = bool(d.get("auto_repeat", self.auto_repeat))
            self.vault_slvx = float(d.get("vault_slvx", self.vault_slvx))
            self.vault_pnl = float(d.get("vault_pnl", self.vault_pnl))
            self.vault_wins = int(d.get("vault_wins", self.vault_wins))
            self.login = str(d.get("login", ""))
            self.wallet_address = str(d.get("wallet_address", ""))
            self.onboarded = bool(d.get("onboarded", False))
        except Exception:
            pass

    def _save_user_prefs(self) -> None:
        try:
            STATE_FILE.write_text(
                json.dumps({
                    "user_angle_deg": self.user_angle_deg,
                    "auto_repeat": self.auto_repeat,
                    "vault_slvx": round(self.vault_slvx, 3),
                    "vault_pnl": round(self.vault_pnl, 3),
                    "vault_wins": self.vault_wins,
                    "login": self.login,
                    "wallet_address": self.wallet_address,
                    "onboarded": self.onboarded,
                }),
                encoding="utf-8",
            )
        except Exception:
            pass

    def setup_profile(self, login: str, wallet_address: str = "") -> Dict[str, Any]:
        with self._lock:
            clean_login = (login or "").strip()[:32] or "pepe_node"
            clean_addr = (wallet_address or "").strip()
            if clean_addr and (not clean_addr.startswith("0x") or len(clean_addr) != 42):
                raise ValueError("Неверный Arbitrum адрес (нужен 0x + 40 символов)")
            if not clean_addr:
                clean_addr = self.wallet_address or _gen_local_address(f"{clean_login}:{time.time()}")
            self.login = clean_login
            self.wallet_address = clean_addr
            self.onboarded = True
            self._save_user_prefs()
        self.refresh_wallet_balance()
        return self.get_state()

    def refresh_wallet_balance(self) -> None:
        addr = self.wallet_address
        if not addr:
            return
        eth = _eth_get_balance(addr)
        slvx = _erc20_balance(TOKEN_ADDRESS, addr)
        with self._lock:
            if eth is not None:
                self.onchain_eth = round(eth, 6)
            if slvx is not None:
                self.onchain_slvx = round(slvx, 4)

    def sync_rpc_once(self) -> bool:
        """Read live spot price directly from Arbitrum One SLVXPool reserves (read-only, 0 gas)."""
        blk_hex = _rpc_call("eth_blockNumber", [])
        r_slvx = _eth_call_uint256(self.pool, SEL_RESERVE_SLVX)
        r_eth = _eth_call_uint256(self.pool, SEL_RESERVE_ETH)
        if not r_slvx or not r_eth or r_slvx <= 0:
            with self._lock:
                self.rpc_connected = False
            return False

        spot = r_eth / float(r_slvx)
        blk = int(blk_hex, 16) if isinstance(blk_hex, str) and blk_hex.startswith("0x") else 0
        now_ms = int(time.time() * 1000)

        with self._lock:
            self.rpc_connected = True
            self.rpc_block = blk
            self.rpc_last_sync = time.time()
            if self.onchain_candles:
                last = self.onchain_candles[-1]
                prev_c = float(last["c"])
                # Append a new live on-chain tick if price moved or >60s passed
                if abs(spot - prev_c) / max(1e-12, prev_c) > 1e-5 or (now_ms - int(last["t"])) >= 60_000:
                    side = "buy" if spot > prev_c else ("sell" if spot < prev_c else None)
                    trade = None
                    if side and abs(spot - prev_c) / max(1e-12, prev_c) > 3e-4:
                        trade = {
                            "t": now_ms,
                            "side": side,
                            "eth": round(abs(spot - prev_c) * 100.0, 8),
                            "slvx": 0.0,
                            "price": spot,
                            "tx": None,
                        }
                    self.onchain_candles.append({
                        "t": max(now_ms, int(last["t"]) + 1000),
                        "round": int(last["round"]) + 1,
                        "l2_block": blk,
                        "o": prev_c,
                        "h": max(prev_c, spot),
                        "l": min(prev_c, spot),
                        "c": spot,
                        "fair": float(last.get("fair") or spot),
                        "phi": float(last.get("phi") or 1.6),
                        "nash": float(last.get("nash") or 0.96),
                        "vol": trade["eth"] if trade else 0.0,
                        "trade": trade,
                        "onchain": True,
                    })
                    if len(self.onchain_candles) > 1200:
                        self.onchain_candles = self.onchain_candles[-1200:]
        return True

    def _rpc_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_rpc_once()
            except Exception:
                pass
            self._stop.wait(15.0)

    def step_sim(self) -> Dict[str, Any]:
        with self._lock:
            last = self.sim_candles[-1]
            prev_c = float(last["c"])
            user_pct = angle_to_pct(self.user_angle_deg)
            realized_pct = self.rng.gauss(user_pct * 0.25, 0.95)
            close = max(1e-9, prev_c * (1.0 + realized_pct / 100.0))
            fair = close * (1.0 + self.rng.gauss(0.0, 0.006))
            spread = abs(close - prev_c) * 0.4 + close * 0.0015
            high = max(prev_c, close) + spread * self.rng.uniform(0.2, 1.0)
            low = max(1e-9, min(prev_c, close) - spread * self.rng.uniform(0.2, 1.0))

            # Simple Nash x Shannon round score for your arrow
            err = abs(realized_pct - user_pct)
            if self.auto_repeat:
                net = round((2.4 - err * 1.45), 2)
                self.vault_slvx = max(10.0, self.vault_slvx + net)
                self.vault_pnl += net
            else:
                net = 0.0

            if err < 0.75:
                self.keeper_name = "YOU"
                self.keeper_is_you = True
                self.vault_wins += 1
            else:
                self.keeper_name = self.rng.choice(["PEPE-01", "SCROOGE", "STEAM-X", "DUCK-V8"])
                self.keeper_is_you = False

            trade = None
            edge_bps = ((fair - close) / max(1e-12, close)) * 10_000.0
            if abs(edge_bps) > 18.0 or self.rng.random() < 0.35:
                side = "buy" if edge_bps >= 0 else "sell"
                eth_sz = round(self.rng.uniform(0.9, 4.2) * 1e-5, 9)
                trade = {
                    "t": int(time.time() * 1000),
                    "side": side,
                    "eth": eth_sz,
                    "slvx": round(eth_sz / close, 2),
                    "price": close,
                    "tx": None,
                }

            self.sim_round += 1
            self.sim_candles.append({
                "t": max(int(time.time() * 1000), int(last["t"]) + 1000),
                "round": self.sim_round,
                "o": prev_c, "h": high, "l": low, "c": close,
                "fair": fair,
                "phi": round(max(0.5, min(4.9, float(last.get("phi", 2.0)) + self.rng.gauss(0, 0.15))), 3),
                "nash": round(max(0.7, min(0.999, float(last.get("nash", 0.96)) + self.rng.gauss(0, 0.008))), 3),
                "vol": trade["eth"] if trade else 0.0,
                "trade": trade,
                "onchain": False,
            })
            if len(self.sim_candles) > 1000:
                self.sim_candles = self.sim_candles[-1000:]
            self._save_user_prefs()
            return self.get_state()

    def set_aim(self, angle_deg: Optional[float] = None, auto_repeat: Optional[bool] = None, mode: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if angle_deg is not None:
                self.user_angle_deg = max(-45.0, min(45.0, float(angle_deg)))
            if auto_repeat is not None:
                self.auto_repeat = bool(auto_repeat)
            if mode in ("onchain", "sim"):
                self.mode = mode
            self._save_user_prefs()
            return self.get_state()

    def get_state(self) -> Dict[str, Any]:
        with self._lock:
            candles = self.onchain_candles if (self.mode == "onchain" and self.onchain_candles) else self.sim_candles
            last = candles[-1] if candles else {"c": 3.85e-5, "fair": 3.85e-5, "phi": 1.6, "nash": 0.96, "round": 0}
            spot = float(last["c"])
            fair = float(last.get("fair") or spot)
            edge_bps = ((fair - spot) / max(1e-12, spot)) * 10_000.0
            return {
                "ok": True,
                "mode": self.mode,
                "rpc_connected": self.rpc_connected,
                "rpc_block": self.rpc_block,
                "pool": self.pool,
                "round": int(last.get("round") or 0),
                "rates": {"eth_usd": 1420.0, "eth_rub": 122000.0},
                "signal": {
                    "spot": spot,
                    "fair": fair,
                    "edge_bps": round(edge_bps, 2),
                    "phi_sl": float(last.get("phi") or 1.6),
                    "nash": float(last.get("nash") or 0.96),
                },
                "keeper": {
                    "name": self.keeper_name if self.mode == "sim" else "ARB-ONE",
                    "is_you": self.keeper_is_you if self.mode == "sim" else False,
                },
                "you": {
                    "login": self.login or "GUEST",
                    "wallet": self.wallet_address,
                    "onboarded": self.onboarded,
                    "onchain_eth": self.onchain_eth,
                    "onchain_slvx": self.onchain_slvx,
                    "angle_deg": round(self.user_angle_deg, 1),
                    "forecast_pct": angle_to_pct(self.user_angle_deg),
                    "auto_repeat": self.auto_repeat,
                    "deposit": round(self.vault_slvx, 2),
                    "pnl": round(self.vault_pnl, 2),
                    "wins": self.vault_wins,
                },
                "candles": candles,
            }


def make_handler(node: SLVXMobileNode):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Dict[str, Any], code: int = HTTPStatus.OK) -> None:
            self._send(code, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

        def _read_json(self) -> Dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html", "/ui.html"):
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", UI_FILE.read_bytes())
            elif path == "/api/state":
                self._json(node.get_state())
            elif path == "/healthz":
                self._json({"ok": True, "mode": node.mode, "rpc": node.rpc_connected})
            else:
                self._send(HTTPStatus.NOT_FOUND, "text/plain", b"not found")

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path == "/api/aim":
                    self._json(node.set_aim(body.get("angle_deg"), body.get("auto_repeat"), body.get("mode")))
                elif path == "/api/step":
                    self._json(node.step_sim())
                elif path == "/api/sync":
                    node.sync_rpc_once()
                    node.refresh_wallet_balance()
                    self._json(node.get_state())
                elif path == "/api/profile":
                    self._json(node.setup_profile(body.get("login", ""), body.get("wallet", "")))
                else:
                    self._json({"ok": False, "error": "not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="SLVX Mobile Light Node")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--mode", choices=("onchain", "sim"), default="onchain")
    args = parser.parse_args()

    node = SLVXMobileNode(mode=args.mode)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(node))
    print(f"[slvx-mobile-node] {args.mode.upper()} ready -> http://{args.host}:{args.port}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[slvx-mobile-node] stopped.")


if __name__ == "__main__":
    main()
