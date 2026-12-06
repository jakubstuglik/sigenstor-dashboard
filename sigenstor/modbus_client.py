"""Read-only Modbus TCP client for Sigenergy SigenStor with contiguous block batching."""
import asyncio
import struct
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusException

from .config import REGISTERS, logger
from .models import Reading

MAX_BATCH_SPAN = 24  # max holding registers in a single batched read


def _build_register_batches(registers: Dict[str, Dict[str, Any]]) -> List[Tuple[int, int, List[Tuple[str, Dict[str, Any]]]]]:
    """Group nearby registers into contiguous (start_addr, total_count, [(key, def), ...]) batches."""
    items = sorted(registers.items(), key=lambda kv: kv[1]["addr"])
    if not items:
        return []

    batches: List[Tuple[int, int, List[Tuple[str, Dict[str, Any]]]]] = []
    cur_start = items[0][1]["addr"]
    cur_end = cur_start + items[0][1]["count"]
    cur_items: List[Tuple[str, Dict[str, Any]]] = [items[0]]

    for key, reg_def in items[1:]:
        addr = reg_def["addr"]
        end = addr + reg_def["count"]
        if end - cur_start <= MAX_BATCH_SPAN:
            cur_end = max(cur_end, end)
            cur_items.append((key, reg_def))
        else:
            batches.append((cur_start, cur_end - cur_start, cur_items))
            cur_start = addr
            cur_end = end
            cur_items = [(key, reg_def)]

    batches.append((cur_start, cur_end - cur_start, cur_items))
    return batches


class SigenModbusClient:
    def __init__(self, ip: str, port: int, slave_id: int):
        self.ip = ip
        self.port = port
        self.slave_id = slave_id
        self.client: Optional[AsyncModbusTcpClient] = None
        self.connected = False

    async def connect(self) -> bool:
        """Close any stale socket before reconnecting to prevent half-open stalls."""
        await self.close()
        try:
            self.client = AsyncModbusTcpClient(host=self.ip, port=self.port, timeout=5)
            self.connected = await self.client.connect()
            if self.connected:
                logger.debug(f"Connected to Modbus TCP at {self.ip}:{self.port}")
            else:
                logger.debug("Modbus connect returned False")
            return self.connected
        except Exception as e:
            logger.debug(f"Modbus connect error: {e}")
            self.connected = False
            return False

    async def close(self) -> None:
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
        self.connected = False

    def _decode(self, regs: List[int], dtype: str) -> Optional[int]:
        if not regs:
            return None
        if dtype == "uint16":
            return regs[0]
        if dtype == "int16":
            val = regs[0]
            return val if val < 0x8000 else val - 0x10000
        if dtype in ("uint32", "int32"):
            if len(regs) < 2:
                return None
            raw_bytes = struct.pack(">HH", regs[0], regs[1])
            return struct.unpack(">I" if dtype == "uint32" else ">i", raw_bytes)[0]
        raise ValueError(f"Unsupported Modbus register dtype: {dtype!r}")

    async def read_register(self, reg_def: Dict[str, Any]) -> Optional[float]:
        """Read a single register definition and return scaled value."""
        if not self.client or not self.connected:
            return None
        try:
            addr = reg_def["addr"]
            count = reg_def["count"]
            dtype = reg_def["dtype"]
            scale = reg_def.get("scale", 1.0)

            result = await self.client.read_holding_registers(
                address=addr, count=count, device_id=self.slave_id
            )
            if result.isError():
                # A Modbus exception response (e.g. Illegal Data Address on optional register)
                # does NOT mean the TCP connection is dead — only log and return None.
                logger.debug(f"Modbus error reading {addr}: {result}")
                return None

            raw = self._decode(result.registers, dtype)
            if raw is None:
                return None
            return float(raw) * float(scale)
        except (ConnectionException, OSError, asyncio.TimeoutError) as e:
            logger.debug(f"Modbus transport error at {reg_def['addr']}: {e}")
            self.connected = False
            return None
        except ModbusException as e:
            logger.debug(f"ModbusException at {reg_def['addr']}: {e}")
            self.connected = False
            return None
        except Exception as e:
            logger.warning(f"Unexpected read error at {reg_def['addr']}: {e}")
            self.connected = False
            return None

    async def _read_batch(
        self, start_addr: int, total_count: int, items: List[Tuple[str, Dict[str, Any]]]
    ) -> Dict[str, Optional[float]]:
        """Try reading a contiguous block in one round-trip; fall back per-register on Modbus error."""
        values: Dict[str, Optional[float]] = {}
        if not self.client or not self.connected:
            return values

        try:
            result = await self.client.read_holding_registers(
                address=start_addr, count=total_count, device_id=self.slave_id
            )
            if not result.isError() and len(result.registers) >= total_count:
                regs = result.registers
                for key, reg_def in items:
                    offset = reg_def["addr"] - start_addr
                    slice_regs = regs[offset : offset + reg_def["count"]]
                    raw = self._decode(slice_regs, reg_def["dtype"])
                    values[key] = (float(raw) * float(reg_def.get("scale", 1.0))) if raw is not None else None
                return values
            logger.debug(f"Batched Modbus read {start_addr}..{start_addr + total_count - 1} returned error; falling back per-register")
        except (ConnectionException, OSError, asyncio.TimeoutError) as e:
            logger.debug(f"Modbus transport error during batch read at {start_addr}: {e}")
            self.connected = False
            return values
        except Exception as e:
            logger.debug(f"Batch read exception at {start_addr}, falling back per-register: {e}")

        # Fallback: read each register individually so optional unsupported registers don't block core ones
        for key, reg_def in items:
            if not self.connected:
                break
            values[key] = await self.read_register(reg_def)
        return values

    async def read_all(self) -> Optional[Reading]:
        """Read all defined registers using batched contiguous reads + compute derived load."""
        if not self.connected:
            if not await self.connect():
                self.connected = False
                return None

        data: Dict[str, Any] = {}
        for start_addr, total_count, items in _build_register_batches(REGISTERS):
            if not self.connected:
                break
            batch_vals = await self._read_batch(start_addr, total_count, items)
            data.update(batch_vals)

        # Critical: if SOC is missing, reject partial reading to avoid poisoning UI/DB.
        if data.get("soc") is None:
            logger.debug("SOC read failed or missing; returning None")
            return None

        pv = data.get("pv_power") or 0.0
        bat = data.get("battery_power") or 0.0
        grid = data.get("grid_power") or 0.0
        load = pv + grid - bat

        return Reading(
            timestamp=datetime.now(timezone.utc).isoformat(),
            soc=data.get("soc"),
            pv_power=data.get("pv_power"),
            battery_power=data.get("battery_power"),
            grid_power=data.get("grid_power"),
            load_power=round(load, 3),
            grid_status=int(data["grid_status"]) if data.get("grid_status") is not None else None,
            battery_max_charge_power=data.get("battery_max_charge_power"),
            battery_max_discharge_power=data.get("battery_max_discharge_power"),
            battery_voltage=data.get("battery_voltage"),
            inverter_temp=data.get("inverter_temp"),
            raw=dict(data),
        )

    async def read_ess_limits(self) -> Optional[Dict[str, Optional[float]]]:
        """Read-only fetch of Sigenergy Plant ESS SOC limits (holding registers 40046-40048, scale 0.1%).
          - 40046: Backup SOC (grid-tied discharge floor reserved for outage backup)
          - 40047: Charge Cut-Off SOC
          - 40048: Discharge Cut-Off SOC
        Never tears down the connection on an unsupported register exception.
        """
        if not self.client or not self.connected:
            return None
        try:
            rr = await self.client.read_holding_registers(
                address=40046, count=3, device_id=self.slave_id
            )
            if rr.isError() or len(rr.registers) < 3:
                return None
            vals = [round(float(r) * 0.1, 1) for r in rr.registers[:3]]
            backup_soc = vals[0] if 0.0 <= vals[0] <= 100.0 else None
            charge_soc = vals[1] if 0.0 <= vals[1] <= 100.0 else None
            disch_soc = vals[2] if 0.0 <= vals[2] <= 100.0 else None
            return {
                "backup_soc": backup_soc,
                "charge_cutoff_soc": charge_soc,
                "discharge_cutoff_soc": disch_soc,
            }
        except Exception as e:
            logger.debug(f"ESS limits read skipped: {e}")
            return None

    async def test_connection(self, timeout: float = 6.0) -> Tuple[bool, str]:
        """Quick bounded test: connect and read SOC."""
        async def _probe() -> Tuple[bool, str]:
            ok = await self.connect()
            if not ok:
                return False, "Cannot connect to Modbus TCP server"
            try:
                val = await self.read_register(REGISTERS["soc"])
                if val is not None:
                    return True, f"OK - SOC = {val:.1f}%"
                return False, "Connected but failed to read SOC register"
            finally:
                await self.close()

        try:
            return await asyncio.wait_for(_probe(), timeout=timeout)
        except asyncio.TimeoutError:
            await self.close()
            return False, f"Connection timed out after {timeout:.0f}s"
        except Exception as e:
            await self.close()
            return False, f"Test failed: {e}"
