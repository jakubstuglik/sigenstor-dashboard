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

    @staticmethod
    def _decode_u64(regs: List[int]) -> Optional[int]:
        if len(regs) < 4:
            return None
        return (regs[0] << 48) | (regs[1] << 32) | (regs[2] << 16) | regs[3]

    @staticmethod
    def _decode_ascii(regs: List[int]) -> str:
        raw = b"".join(struct.pack(">H", r) for r in regs)
        return raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()

    async def read_diagnostics(
        self,
        inverter_slave_id: int = 1,
        include_identity: bool = False,
    ) -> Dict[str, Any]:
        """Read-only fetch of extended SigenStor hardware diagnostics from both:
          - Plant (slave 247): EMS mode, plant state, SOH, ESS cutoff limits, lifetime U64 energy meters
          - Inverter (slave 1): model/FW, cell temps & voltage, PCS temp, 3-phase L1/L2/L3 V/I, Hz, PF, PV1-PV4 MPPT
        Every block is fault-isolated so unsupported registers on older/other firmware never affect polling.
        """
        out: Dict[str, Any] = {}
        if not self.client or not self.connected:
            return out

        # 1) Plant ESS SOC limits (holding 40046-40048)
        lims = await self.read_ess_limits()
        if lims:
            out.update(lims)

        # 2) Plant system time (30000-30001), TZ offset (30002), EMS work mode (30003), state (30051), plant SOH (30087)
        plant_time_ep: Optional[int] = None
        try:
            rr = await self.client.read_input_registers(address=30000, count=4, device_id=self.slave_id)
            if not rr.isError() and len(rr.registers) >= 4:
                pt = self._decode(rr.registers[0:2], "uint32")
                if pt and pt > 1_500_000_000:
                    plant_time_ep = pt
                out["ems_work_mode"] = int(rr.registers[3])
        except Exception:
            try:
                rr = await self.client.read_input_registers(address=30003, count=1, device_id=self.slave_id)
                if not rr.isError() and rr.registers:
                    out["ems_work_mode"] = int(rr.registers[0])
            except Exception:
                pass
        try:
            rr = await self.client.read_input_registers(address=30051, count=1, device_id=self.slave_id)
            if not rr.isError() and rr.registers:
                out["plant_state"] = int(rr.registers[0])
        except Exception:
            pass
        try:
            rr = await self.client.read_input_registers(address=30087, count=1, device_id=self.slave_id)
            if not rr.isError() and rr.registers:
                soh = round(float(rr.registers[0]) * 0.1, 1)
                if 0.0 < soh <= 100.0:
                    out["battery_soh"] = soh
        except Exception:
            pass

        # 3) Plant lifetime hardware energy meters (30200..30239, U64 * 0.01 kWh)
        try:
            rr = await self.client.read_input_registers(address=30200, count=40, device_id=self.slave_id)
            if not rr.isError() and len(rr.registers) >= 40:
                regs = rr.registers
                def _kwh(off: int) -> Optional[float]:
                    v = self._decode_u64(regs[off : off + 4])
                    return round(v * 0.01, 2) if (v is not None and v < 10**11) else None

                out["lifetime_bat_charge_kwh"] = _kwh(0)     # 30200
                out["lifetime_bat_discharge_kwh"] = _kwh(4)  # 30204
                out["lifetime_grid_import_kwh"] = _kwh(16)   # 30216
                out["lifetime_grid_export_kwh"] = _kwh(20)   # 30220
                out["lifetime_load_kwh"] = _kwh(28)          # 30228
                out["lifetime_pv_kwh"] = _kwh(36)            # 30236
        except Exception:
            pass

        # 4) Inverter identity (cached once per connection/startup; omits serial for privacy)
        if include_identity and inverter_slave_id > 0:
            try:
                rr_m = await self.client.read_input_registers(address=30500, count=15, device_id=inverter_slave_id)
                if not rr_m.isError() and rr_m.registers:
                    model_str = self._decode_ascii(rr_m.registers)
                    if model_str:
                        out["model"] = model_str
            except Exception:
                pass
            try:
                rr_f = await self.client.read_input_registers(address=30525, count=15, device_id=inverter_slave_id)
                if not rr_f.isError() and rr_f.registers:
                    fw_str = self._decode_ascii(rr_f.registers)
                    if fw_str:
                        out["firmware"] = fw_str
            except Exception:
                pass
            try:
                rr_r = await self.client.read_input_registers(address=30540, count=10, device_id=inverter_slave_id)
                if not rr_r.isError() and len(rr_r.registers) >= 10:
                    rp = self._decode(rr_r.registers[0:2], "uint32")
                    rc = self._decode(rr_r.registers[8:10], "uint32")
                    if rp and 0 < rp <= 500000:
                        out["rated_power_kw"] = round(rp * 0.001, 2)
                    if rc and 0 < rc <= 500000:
                        out["rated_battery_kwh"] = round(rc * 0.01, 2)
            except Exception:
                pass

        # 5) Inverter ESS battery cell health (30602-30604 & 30620-30621)
        if inverter_slave_id > 0:
            try:
                rr = await self.client.read_input_registers(address=30602, count=3, device_id=inverter_slave_id)
                if not rr.isError() and len(rr.registers) >= 3:
                    soh = round(float(rr.registers[0]) * 0.1, 1)
                    if 0.0 < soh <= 100.0:
                        out["battery_soh"] = soh
                    t_avg = self._decode([rr.registers[1]], "int16")
                    if t_avg is not None and -300 <= t_avg <= 900:
                        out["cell_temp_avg_c"] = round(t_avg * 0.1, 1)
                    v_avg = rr.registers[2]
                    if 1500 <= v_avg <= 5000:
                        out["cell_voltage_avg_v"] = round(v_avg * 0.001, 3)
            except Exception:
                pass
            try:
                rr = await self.client.read_input_registers(address=30620, count=2, device_id=inverter_slave_id)
                if not rr.isError() and len(rr.registers) >= 2:
                    t_max = self._decode([rr.registers[0]], "int16")
                    t_min = self._decode([rr.registers[1]], "int16")
                    if t_max is not None and -300 <= t_max <= 900:
                        out["cell_temp_max_c"] = round(t_max * 0.1, 1)
                    if t_min is not None and -300 <= t_min <= 900:
                        out["cell_temp_min_c"] = round(t_min * 0.1, 1)
            except Exception:
                pass

            # 6) Inverter 3-phase grid telemetry, PCS temp, PF, PV1..PV4 MPPT & startup uptime (31002..31039)
            try:
                rr = await self.client.read_input_registers(address=31002, count=38, device_id=inverter_slave_id)
                if rr.isError() or len(rr.registers) < 25:
                    rr = await self.client.read_input_registers(address=31002, count=33, device_id=inverter_slave_id)
                if not rr.isError() and len(rr.registers) >= 25:
                    regs = rr.registers
                    # offset 0 = 31002
                    freq = round(float(regs[0]) * 0.01, 2)
                    if 40.0 <= freq <= 70.0:
                        out["grid_freq_hz"] = freq
                    pcs_t = self._decode([regs[1]], "int16")
                    if pcs_t is not None and -200 <= pcs_t <= 1200:
                        out["pcs_temp_c"] = round(pcs_t * 0.1, 1)

                    # Phase voltages L1/L2/L3 at 31011..31016 (offsets 9..14)
                    v_l1 = self._decode(regs[9:11], "uint32")
                    v_l2 = self._decode(regs[11:13], "uint32")
                    v_l3 = self._decode(regs[13:15], "uint32")
                    phases_v = [round(v * 0.01, 1) for v in (v_l1, v_l2, v_l3) if v is not None and 5000 <= v <= 40000]
                    if len(phases_v) == 3:
                        out["phase_voltages_v"] = phases_v

                    # Phase currents L1/L2/L3 at 31017..31022 (offsets 15..20)
                    i_l1 = self._decode(regs[15:17], "int32")
                    i_l2 = self._decode(regs[17:19], "int32")
                    i_l3 = self._decode(regs[19:21], "int32")
                    if None not in (i_l1, i_l2, i_l3):
                        out["phase_currents_a"] = [round(abs(x) * 0.01, 2) for x in (i_l1, i_l2, i_l3)]

                    # Power factor at 31023 (offset 21)
                    pf_raw = self._decode([regs[21]], "int16")
                    if pf_raw is not None and -1000 <= pf_raw <= 1000:
                        out["power_factor"] = round(abs(pf_raw) * 0.001, 3)

                    # MPPT count at 31025 (offset 23), PV1..PV4 V/I starting at 31027 (offset 25)
                    n_str = int(regs[23]) if 1 <= regs[23] <= 4 else 0
                    if n_str > 0 and len(regs) >= 25 + n_str * 2:
                        pv_strings = []
                        for idx in range(n_str):
                            off = 25 + idx * 2
                            v_raw = self._decode([regs[off]], "int16") or 0
                            i_raw = self._decode([regs[off + 1]], "int16") or 0
                            v_v = max(0.0, round(v_raw * 0.1, 1)) if v_raw < 15000 else 0.0
                            i_a = max(0.0, round(i_raw * 0.01, 2)) if abs(i_raw) < 10000 else 0.0
                            p_kw = round((v_v * i_a) / 1000.0, 3)
                            pv_strings.append({
                                "name": f"PV{idx + 1}",
                                "voltage_v": v_v,
                                "current_a": i_a,
                                "power_kw": p_kw,
                            })
                        out["pv_strings"] = pv_strings

                    # Inverter startup epoch at 31038..31039 (offsets 36..37)
                    if len(regs) >= 38:
                        st_ep = self._decode(regs[36:38], "uint32")
                        if st_ep and st_ep > 1_500_000_000:
                            ref_ep = plant_time_ep if plant_time_ep else int(datetime.now(timezone.utc).timestamp())
                            if ref_ep >= st_ep:
                                out["inverter_uptime_sec"] = int(ref_ep - st_ep)
            except Exception:
                pass

        return out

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
