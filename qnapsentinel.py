import logging
import asyncio
import re
import socket
import os
import html
import paramiko
import json  # Faltaba importar json explícitamente para get_qnap_stats
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TimedOut, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    Application,
    PicklePersistence  
)

# ==========================================
# ⚙️ CONFIGURACIÓN (EDITAR AQUI)
# ==========================================

TOKEN = "77"
ADMIN_ID = 65  # Tu ID numérico

# 2. Conexión SSH al QNAP (Necesario para GPU y Temps)
# Si el script corre DENTRO del QNAP, usa la IP local o 127.0.0.1
QNAP_HOST = '192.168.0.160' 
QNAP_PORT = 22
QNAP_USER = 'admin'
QNAP_PASS = 'asdsd'

# Ruta del binario de Docker en QNAP
DOCKER_BIN = "/share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker"
# Nombre del contenedor con intel_gpu_tools
GPU_CONTAINER_NAME = "intel_tools"
HANDBRAKE_NAME = "handbrake"
HANDBRAKE_WATCH_FOLDER = "/share/CACHEDEV3_DATA/Seagate18TB/Para_Comprimir"
HANDBRAKE_OUTPUT_FOLDER = "/share/CACHEDEV3_DATA/Seagate18TB/Ya_Comprimidos"

CACHED_NET_SPEED = "⌛ Calculando..."

# ==========================================
# 🗺️ MAPEO DE DISCOS FÍSICOS (Manual)
# ==========================================
# Asocia el nombre 'feo' (sda, sdb...) con tu nombre personalizado.
DISK_MAP = {
    "nvme0n1": "⚡ NVMe DT",      # WD_BLACK SN7100
    "nvme1n1": "⚡ NVMe CH",   # KINGSTON SNVS2000G
    "sda":     "💾 SSD 480GB",       # KINGSTON SUV400 (Disco 1)
    "sdb":     "💿 HD-18TB",           # Seagate Exos/Ironwolf (Disco 2)
    
    # Caja de Expansión QNAP TR-002
    "sde":     "📦 HD 8TB",           # WD Purple 8TB (EXDR#1 Disco 1)
    "sdf":     "📦 HD 10TB",          # WD Purple 10TB (EXDR#1 Disco 2)
    
    # Discos USB Externos (ASMedia) - Calculado por bloques anteriores
    "sdc":     "🔌 Ext 4TB",             # ~3.9M bloques
    "sdd":     "🔌 Ext 3TB"              # ~2.9M bloques
}

# ==========================================
# 🔧 GESTOR SSH (OPTIMIZADO ASYNC)
# ==========================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.WARNING
)
logger = logging.getLogger(__name__)

# ==========================================
# 💾 CACHÉ GLOBAL (Estado del sistema)
# ==========================================
DATA_CACHE = {
    "cpu": 0, "ram": 0, "temp": "N/A", "gpu": None, "gpu_mhz": None,
    "net": "⏳ Calculando...", "uptime": "--",
    "disk_list": [], "top_procs": [], 
    "ssd_cache": {"pct": 0, "hits": 0, "servido": "--", "capacidad": "--", "estado": "N/A"},
    "containers": [], "container_stats": {}, "disk_io": {},
    "handbrake_prog": "", "handbrake_queue": 0,
    "fan": {"text": "N/A", "val": 0, "mode": "Unknown"},
    "last_update": datetime.now()
}



class QnapSSH:
    def __init__(self):
        self.client = None
        self._lock = asyncio.Lock()

    def _connect_backend(self):
        """Lógica interna de conexión (bloqueante)."""
        try:
            # Si ya está conectado y activo, no hacemos nada
            if self.client:
                try:
                    t = self.client.get_transport()
                    if t and t.is_active():
                        return True
                except: pass
            
            # Si llegamos aquí, hay que conectar de cero
            if self.client: 
                try: self.client.close()
                except: pass
            
            self.client = paramiko.SSHClient()
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            self.client.connect(
                QNAP_HOST, port=QNAP_PORT, username=QNAP_USER, password=QNAP_PASS, 
                timeout=15, banner_timeout=15, auth_timeout=15,
                look_for_keys=False, allow_agent=False
            )
            # KeepAlive: Enviar un paquete vacío cada 60s para que no nos echen
            self.client.get_transport().set_keepalive(60)
            return True
        except Exception as e:
            logger.error(f"🔌 SSH Connection Failed: {e}")
            self.client = None
            return False

    async def exec(self, command):
        """Ejecuta comando protegiendo la sesión."""
        async with self._lock: 
            return await asyncio.get_event_loop().run_in_executor(None, self._exec_sync_robust, command)

    def _exec_sync_robust(self, command):
        """Ejecuta con un reintento automático si la conexión estaba muerta."""
        for attempt in range(2): # Intentamos 2 veces
            if not self._connect_backend():
                return None
                
            try:
                # Ejecutamos el comando
                stdin, stdout, stderr = self.client.exec_command(command, timeout=20)
                out = stdout.read().decode(errors="ignore").strip()
                err = stderr.read().decode(errors="ignore").strip()

                if out: return out
                # Si es un error de "comando no encontrado", no es culpa de la conexión
                if err and ("not found" in err or "No such" in err):
                    return None
                # Si hay error pero la conexión sigue viva, devolvemos None pero no cerramos
                if err:
                    logger.warning(f"⚠️ SSH Stderr: {err[:50]}")
                    return None
                return None # Salida vacía

            except (paramiko.SSHException, socket.error) as e:
                # Si falla por red (socket cerrado), forzamos reinicio y reintentamos el bucle
                logger.warning(f"⚠️ SSH Connection dropped ({e}). Reconnecting...")
                self.client = None # Esto forzará reconexión en la siguiente vuelta del 'for'
                continue
            
            except Exception as e:
                logger.error(f"❌ SSH Error General: {e}")
                return None
        
        return None

# Instancia global SSH
ssh = QnapSSH()

async def restricted(update: Update):
    if not update.effective_user: return False
    return update.effective_user.id == ADMIN_ID

def draw_bar(percent, length=10):
    if percent is None: percent = 0
    
    # Lógica de semáforo
    if percent < 60:
        fill = "🟩"  # Normal
    elif percent < 85:
        fill = "🟧"  # Aviso
    else:
        fill = "🟥"  # Crítico
        
    empty = "⬜️"
    
    filled = int(length * percent / 100)
    filled = min(filled, length)
    bar = fill * filled + empty * (length - filled)
    return f"{bar} {percent:.1f}%"

def get_load_emoji(percent):
    """Devuelve un emoticono según la carga."""
    if percent is None: return "⚪"
    try:
        p = float(percent)
    except: return "⚪"
    
    if p < 40: return "🟢"
    if p < 60: return "🟡"
    if p < 80: return "🟠"
    if p < 90: return "🔴"
    return "🟣"

# ==========================================
# 📊 ESTADÍSTICAS REMOTAS (ASÍNCRONAS)
# ==========================================

async def get_ssd_cache_stats():
    """Extrae datos de caché SSD."""
    stats = {"pct": 0.0, "hits": 0, "servido": "Seagate 18TB", "capacidad": "1.60 TB", "estado": "✅ Preparado"}
    try:
        cmd = "dmsetup status | grep -E 'vg256-lv256|vg290-lv3' && qcli_storage -p | grep 'Cache Volume'"
        output = await ssh.exec(cmd)
        
        if not output: return stats

        lines = output.split('\n')
        for line in lines:
            parts = line.split()
            if not parts: continue
            
            if "vg256-lv256" in line:
                ratios = [p for p in parts if "/" in p]
                if len(ratios) >= 2:
                    try:
                        u, t = ratios[1].split('/')
                        stats["pct"] = (int(u) / int(t)) * 100
                    except: pass
            
            if "vg290-lv3" in line and "policy:" in line:
                try:
                    idx = parts.index("policy:")
                    stats["hits"] = int(parts[idx + 2])
                except: pass

            if "Cache" in line and "Volume" in line:
                stats["capacidad"] = parts[3]

        return stats
    except Exception: return stats

async def get_network_speed_async():
    """Calcula velocidad de red (tarda 1s en ejecutarse en remoto)."""
    try:
        # Ejecutamos el sleep en el QNAP para no gestionar tiempos en Python
        cmd = "cat /proc/net/dev && sleep 1 && cat /proc/net/dev"
        output = await ssh.exec(cmd)
        
        if not output: return "N/A"

        lines = output.split('\n')
        # Buscamos donde se repite la cabecera para dividir las dos tomas
        split_idx = -1
        for i, line in enumerate(lines[2:], 2):
            if "Receive" in line or "face" in line:
                split_idx = i
                break
        
        if split_idx == -1: return "N/A"

        snap1 = lines[:split_idx]
        snap2 = lines[split_idx:]

        def sum_interfaces(lines_list):
            rx_t, tx_t = 0, 0
            for line in lines_list:
                if ":" in line:
                    parts = line.split(":")
                    iface = parts[0].strip()
                    if iface.startswith("eth") or iface.startswith("bond"):
                        metrics = parts[1].split()
                        if len(metrics) >= 9:
                            rx_t += int(metrics[0])
                            tx_t += int(metrics[8])
            return rx_t, tx_t

        rx1, tx1 = sum_interfaces(snap1)
        rx2, tx2 = sum_interfaces(snap2)

        rx_mb = (rx2 - rx1) / 1024 / 1024
        tx_mb = (tx2 - tx1) / 1024 / 1024
        
        return f"⬇️ {rx_mb:.1f} MB/s | ⬆️ {tx_mb:.1f} MB/s"
    except Exception: return "N/A"

async def get_disk_io_async():
    """Calcula I/O (MB/s) y % de Uso del disco."""
    io_data = {}
    try:
        # Leemos dos veces con 1s de diferencia
        cmd = "cat /proc/diskstats && sleep 1 && cat /proc/diskstats"
        output = await ssh.exec(cmd)
        
        if not output: return io_data

        lines = output.split('\n')
        count = len(lines)
        if count < 2: return io_data
        
        half = count // 2
        snap1 = lines[:half]
        snap2 = lines[half:]

        def parse_diskstats(lines_list):
            d = {}
            for line in lines_list:
                parts = line.split()
                # Necesitamos al menos 13 columnas para sacar el tiempo de uso
                if len(parts) >= 13:
                    dev_name = parts[2]
                    if re.match(r'^(sd[a-z]+|nvme\d+n\d+)$', dev_name):
                        # Campo 6 (idx 5): sectores leídos
                        # Campo 10 (idx 9): sectores escritos
                        # Campo 13 (idx 12): tiempo dedicado a I/O (ms)
                        sectors_read = int(parts[5])
                        sectors_written = int(parts[9])
                        time_io_ms = int(parts[12])
                        d[dev_name] = (sectors_read, sectors_written, time_io_ms)
            return d

        data1 = parse_diskstats(snap1)
        data2 = parse_diskstats(snap2)

        for dev, (r1, w1, t1) in data1.items():
            if dev in data2:
                r2, w2, t2 = data2[dev]
                
                # 1. Velocidad MB/s
                read_mb = (r2 - r1) * 512 / 1024 / 1024
                write_mb = (w2 - w1) * 512 / 1024 / 1024
                
                # 2. Porcentaje de uso (Tiempo ocupado / Tiempo total)
                # Como el intervalo es 'sleep 1' (1000ms), la diferencia de ms es directamente el % x 10
                delta_ms = t2 - t1
                util_pct = delta_ms / 10.0 
                if util_pct > 100: util_pct = 100.0 # Corrección por pequeños desfases de tiempo

                # Solo mostramos si hay actividad real (> 0.1 MB/s O > 5% de uso)
                if read_mb > 0.1 or write_mb > 0.1 or util_pct > 5:
                    # EMOJI DE CARGA SEGÚN %
                    load_icon = "🟢"
                    if util_pct > 50: load_icon = "🟡"
                    if util_pct > 80: load_icon = "🔴"
                    if util_pct > 95: load_icon = "🔥"

                    io_data[dev] = f"⬇️{read_mb:.1f} ⬆️{write_mb:.1f} MB/s | {load_icon} {util_pct:.0f}%"
        
        return io_data
    except Exception: return {}

async def get_uptime():
    try:
        output = await ssh.exec("cat /proc/uptime")
        seconds = float(output.split()[0])
        days = int(seconds // 86400)
        hours = int((seconds % 86400) // 3600)
        return f"{days}d {hours}h"
    except: return "??"

async def get_qnap_stats():
    """Obtiene CPU, RAM, GPU y Temp en UNA SOLA LLAMADA SSH."""
    data = {"cpu": 0, "ram": 0, "gpu": None, "gpu_mhz": None, "temp": "N/A"}

    # Juntamos TODO en una línea gigante separada por ___SEP___
    # 1. CPU (top)
    # 2. Separador
    # 3. GPU (cat json)
    # 4. Separador
    # 5. RAM (meminfo)
    # 6. Separador
    # 7. TEMP
    
    cmd_unified = (
        "top -bn1 | egrep '^(CPU:|Cpu\\(s\\):)' | awk '{print 100 - $8}'; "
        "echo '___SEP___'; "
        "test -f /tmp/gpu_stats.json && cat /tmp/gpu_stats.json || echo '{}'; "
        "echo '___SEP___'; "
        "cat /proc/meminfo; "
        "echo '___SEP___'; "
        "cat /sys/class/hwmon/hwmon0/temp1_input"
    )

    out = await ssh.exec(cmd_unified)
    if not out: return data

    try:
        parts = out.split('___SEP___')
        if len(parts) < 4: return data

        # --- A. CPU ---
        try: data["cpu"] = float(parts[0].strip().split('\n')[0])
        except: pass

        # --- B. GPU ---
        raw_json = parts[1].strip()
        if raw_json and "{" in raw_json:
            try:
                # Lógica simple para JSON
                gpu_data = json.loads(raw_json)
                latest = gpu_data[-1] if isinstance(gpu_data, list) else gpu_data
                if latest:
                    data["gpu_mhz"] = float(latest.get('frequency', {}).get('actual', 0) or 0)
                    engines = latest.get('engines', {})
                    max_busy = 0.0
                    for eng in engines.values():
                        b = float(eng.get('busy', 0) or 0)
                        if b > max_busy: max_busy = b
                    data["gpu"] = max_busy
            except: pass

        # --- C. RAM ---
        mem_info = {}
        for line in parts[2].strip().split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                mem_info[k.strip()] = int(v.strip().split()[0])
        total = mem_info.get("MemTotal", 1)
        free = mem_info.get("MemAvailable", mem_info.get("MemFree", 0))
        data["ram"] = ((total - free) / total) * 100

        # --- C. RAM ---
        mem_part = parts[2].strip()
        mem_info = {}
        
        # 1. Convertimos TODO el texto de memoria a un diccionario
        for line in mem_part.split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                try:
                    # Limpiamos y guardamos (ej: 'Dirty': 4500)
                    mem_info[k.strip()] = int(v.strip().split()[0])
                except: pass
        
        # 2. Cálculos normales de RAM
        total = mem_info.get("MemTotal", 1)
        free = mem_info.get("MemAvailable", mem_info.get("MemFree", 0))
        data["ram"] = ((total - free) / total) * 100

        # 3. EXTRAEMOS DIRTY/WRITEBACK DIRECTAMENTE (Sin Regex)
        # Como ya están en el diccionario mem_info, solo los leemos.
        # Vienen en kB, dividimos por 1024 para tener MB.
        data["ram_dirty"] = mem_info.get("Dirty", 0) / 1024
        data["ram_wb"] = mem_info.get("Writeback", 0) / 1024

        # --- D. TEMP ---
        try: data["temp"] = str(int(int(parts[3].strip()) / 1000))
        except: pass

    except Exception as e:
        logger.error(f"Error parsing unified stats: {e}")

    return data

async def get_top_processes():
    try:
        cmd = "top -b -n 1 | head -n 20"
        output = await ssh.exec(cmd)
        
        parsed = []
        if output:
            lines = output.split("\n")
            for line in lines:
                parts = line.split()
                if len(parts) > 8 and parts[0].isdigit():
                    try:
                        cpu_val = float(parts[7])
                        full_cmd = parts[8]
                        name = full_cmd.split("/")[-1].replace('[', '').replace(']', '')
                        if cpu_val > 0.5:
                            parsed.append((name, cpu_val))
                    except: pass
        
        parsed.sort(key=lambda x: x[1], reverse=True)
        final_list = []
        for name, cpu in parsed[:5]:
            final_list.append(f"▫️ {name[:12]} <code>{cpu}%</code>")
        return final_list
    except Exception: return []

async def get_disk_usage():
    try:
        cmd = "df -h | grep '/share'"
        output = await ssh.exec(cmd)
        disks_dict = {}
        
        if output:
            for line in output.split("\n"):
                parts = line.split()
                if len(parts) >= 5:
                    fs = parts[0]
                    path = parts[-1]
                    if fs in ("tmpfs", "udev", "overlay", "hdsfusemnt", "none"): continue

                    name = None
                    if path == "/share/CACHEDEV1_DATA": name = "💾 Sistema"
                    elif path == "/share/CACHEDEV3_DATA": name = "💿 Seagate 18TB"
                    elif path == "/share/CACHEDEV4_DATA": name = "⚡ M2-2TB"
                    elif "DEV0101_1" in path: name = "🔌 USB 8TB"
                    elif "DEV0102_1" in path: name = "🔌 USB 10TB"
                    elif "DEV3301_1" in path: name = "🔌 USB 4TB"
                    elif "DEV3307_1" in path: name = "🔌 USB 3TB"

                    if name:
                        try:
                            disks_dict[name] = {
                                'name': name,
                                'pct': int(parts[-2].replace('%', '')),
                                'used': parts[-4],
                                'free': parts[-3]
                            }
                        except: pass
        
        final_list = list(disks_dict.values())
        final_list.sort(key=lambda x: x['name'])
        return final_list
    except Exception: return []

# ==========================================
# 🐳 FUNCIONES DOCKER (ASÍNCRONAS)
# ==========================================

async def get_docker_containers():
    containers = []
    # Usamos formato rápido para parsear fácil
    cmd = f'{DOCKER_BIN} ps -a --format "{{{{.ID}}}}|{{{{.Names}}}}|{{{{.State}}}}|{{{{.Status}}}}"'
    output = await ssh.exec(cmd)
    
    if output:
        lines = output.split("\n")
        for line in lines:
            if "|" not in line: continue
            try:
                cid, name, state, status_text = line.split("|")
                containers.append({
                    "id": cid, "name": name, "state": state, "status_desc": status_text
                })
            except: pass
        containers.sort(key=lambda x: x['name'])
    return containers

async def get_bulk_container_stats():
    """Obtiene CPU/RAM de todos los containers de golpe."""
    stats_dict = {}
    try:
        cmd = f"{DOCKER_BIN} stats --no-stream --format '{{{{.Name}}}}|{{{{.CPUPerc}}}}|{{{{.MemUsage}}}}'"
        output = await ssh.exec(cmd)
        
        if output:
            lines = output.split("\n")
            for line in lines:
                if "|" in line:
                    parts = line.split("|")
                    if len(parts) >= 3:
                        name = parts[0].strip()
                        cpu = parts[1].strip()
                        mem = parts[2].split("/")[0].strip() 
                        stats_dict[name] = {'cpu': cpu, 'mem': mem}
    except Exception: pass
    return stats_dict

async def get_handbrake_progress():
    try:
        cmd = f"{DOCKER_BIN} logs --tail 5 {HANDBRAKE_NAME}"
        logs = await ssh.exec(cmd)
        if logs:
            matches = re.findall(r'(\d+\.\d+)\s*%', logs)
            if matches: return f"🔨 {matches[-1]}%"
    except Exception: pass
    return ""

async def get_handbrake_queue_count():
    try:
        cmd_src = f"find {HANDBRAKE_WATCH_FOLDER} -type f"
        src_raw = await ssh.exec(cmd_src)
        if not src_raw or "No such file" in src_raw: return 0

        cmd_dest = f"find {HANDBRAKE_OUTPUT_FOLDER} -type f"
        dest_raw = await ssh.exec(cmd_dest)
        
        # Lógica de conjuntos (Set) para comparar rápido
        def extract_names(raw_output):
            names = set()
            if not raw_output: return names
            for line in raw_output.split('\n'):
                line = line.strip()
                if line:
                    filename = line.split('/')[-1] 
                    basename = filename.rsplit('.', 1)[0]
                    if basename: names.add(basename)
            return names

        src_files = extract_names(src_raw)
        dest_files = extract_names(dest_raw)
        return len(src_files - dest_files)
    except Exception: return 0

async def get_container_stats_single(name):
    """Para la vista detallada de un solo container."""
    cmd = f"{DOCKER_BIN} stats --no-stream --format '{{{{.CPUPerc}}}}|{{{{.MemUsage}}}}' {name}"
    output = await ssh.exec(cmd)
    if output:
        try:
            cpu, mem = output.split("|")
            return cpu, mem.split("/")[0].strip()
        except: pass
    return "0%", "0M"

async def control_container(name, action):
    cmd = f"{DOCKER_BIN} {action} {name}"
    output = await ssh.exec(cmd)
    if output and name in output:
        return True, f"✅ {action.upper()} enviado a {name}"
    else:
        return False, f"⚠️ Posible error al ejecutar {action}"

async def get_container_logs(name):
    # Bajamos de 20 a 10 líneas para que la respuesta sea más ligera
    cmd = f"{DOCKER_BIN} logs --tail 10 {name}"
    return await ssh.exec(cmd) or "Sin logs o error de conexión."

# ==========================================
# 💨 FUNCIONES VENTILADOR (ASÍNCRONAS)
# ==========================================

async def get_fan_info_async():
    info = {'val': 0, 'mode': 'Unknown', 'text': 'N/A'}
    try:
        cmd = (
            f"/sbin/qcli -l user={QNAP_USER} pw='{QNAP_PASS}' saveauthsid=yes > /dev/null && "
            f"/sbin/qcli_hardware -F"
        )
        output = await ssh.exec(cmd)
        if not output: return info

        type_match = re.search(r'fan_type\s+(\d+)', output)
        if type_match:
            fan_type = type_match.group(1)
            if fan_type == "1":
                mode_match = re.search(r'fan_mode\s+(\d+)', output)
                profile = "Auto"
                if mode_match:
                    m = mode_match.group(1)
                    if m == "0": profile = "Normal"
                    elif m == "1": profile = "Silencioso"
                    elif m == "2": profile = "Rendimiento"
                info['mode'] = "Auto"
                info['text'] = f"🤖 Smart ({profile})"
            else:
                speed_match = re.search(r'fan_speed\s+(\d+)', output)
                if speed_match:
                    val = int(speed_match.group(1))
                    info['val'] = val
                    info['mode'] = "Manual"
                    info['text'] = f"🛠️ {val}% (Manual)"
    except Exception: pass
    return info

async def set_fan_control(mode_type, speed=None):
    try:
        param = ""
        if mode_type == 0 and speed is not None:
            param = f"fan_type=0 fan_speed={speed}"
        elif mode_type == 1:
            param = "fan_type=1 fan_action=0 fan_mode=2"
            
        cmd = (
            f"/sbin/qcli -l user={QNAP_USER} pw='{QNAP_PASS}' saveauthsid=yes > /dev/null && "
            f"/sbin/qcli_hardware -f {param}"
        )
        await ssh.exec(cmd)
        return True
    except: return False

async def get_heavy_io_processes():
    """Versión ESTABLE: Monitor de Disco + Lista de Conectados a Samba (Sin cuelgues)."""
    try:
        # --- 1. MONITOR DE DISCO (Infalible) ---
        cmd_disk = "grep . /proc/[0-9]*/io 2>/dev/null | awk -F'[:/ ]+' '/read_bytes/{r=$NF} /write_bytes/{print $3, r, $NF}'"
        
        # TOMA 1
        out1 = await ssh.exec(cmd_disk)
        data1 = {}
        if out1:
            for l in out1.splitlines():
                p = l.split()
                if len(p)==3: data1[p[0]] = (int(p[1]), int(p[2]))

        # ESPERA 3 SEGUNDOS
        await asyncio.sleep(3)

        # TOMA 2
        out2 = await ssh.exec(cmd_disk)
        data2 = {}
        if out2:
            for l in out2.splitlines():
                p = l.split()
                if len(p)==3: data2[p[0]] = (int(p[1]), int(p[2]))

        # CÁLCULOS
        deltas = []
        smb_detected = False
        
        for pid, (r2, w2) in data2.items():
            if pid in data1:
                r1, w1 = data1[pid]
                rspd = (r2 - r1) / 1048576 / 3.0
                wspd = (w2 - w1) / 1048576 / 3.0
                if rspd > 0.1 or wspd > 0.1:
                    deltas.append((pid, rspd, wspd))

        deltas.sort(key=lambda x: x[1] + x[2], reverse=True)
        
        if not deltas:
             return "👻 <b>Sin actividad relevante</b> (< 0.1 MB/s)"

        # NOMBRES DE PROCESOS
        top_pids = [x[0] for x in deltas[:8]]
        cmd_names = "cat " + " ".join([f"/proc/{p}/stat" for p in top_pids])
        out_names = await ssh.exec(cmd_names)
        
        pid_map = {}
        if out_names:
            for line in out_names.splitlines():
                try:
                    parts = line.split()
                    pid = parts[0]
                    name = line.split('(')[1].split(')')[0]
                    pid_map[pid] = name
                    if "ksmbd" in name or "smbd" in name: smb_detected = True
                except: pass

        # --- 2. CONSTRUIR MENSAJE ---
        msg = ""
        for pid, r, w in deltas[:8]:
            name = pid_map.get(pid, pid)
            icon = "📦"
            if "plex" in name.lower(): icon = "🎬"
            elif "qbit" in name.lower(): icon = "⬇️"
            elif "ksmbd" in name.lower() or "smbd" in name.lower(): icon = "🔌"
            elif "dockerd" in name.lower(): icon = "🐳"
            
            msg += f"{icon} <b>{name[:15]}</b>: 📉{r:.1f} | 📈{w:.1f} MB/s\n"

        # --- 3. SI HAY SAMBA, LISTAR CONECTADOS (Netstat simple) ---
        if smb_detected:
            msg += "─────────────────────────\n"
            msg += "🕵️ <b>CONEXIONES SAMBA ACTIVAS:</b>\n"
            
            # Comando rápido para ver IPs conectadas al puerto 445
            cmd_net = "netstat -tn 2>/dev/null | awk '$4 ~ /:445$/ && $6 == \"ESTABLISHED\" {print $5}' | cut -d: -f1 | sort | uniq"
            out_net = await ssh.exec(cmd_net)
            
            if out_net:
                for ip in out_net.splitlines():
                    ip = ip.strip()
                    if not ip: continue
                    # Intentar sacar el nombre del PC
                    try:
                        n = await ssh.exec(f"nmblookup -A {ip} | grep '<00>' | head -1 | awk '{{print $1}}'")
                        name = f"({n.strip()})" if n else ""
                    except: name = ""
                    
                    msg += f"💻 <b>{ip}</b> {name}\n"
            else:
                msg += "⚠️ No detecto IPs (¿Error o VPN?)\n"

        return msg

    except Exception as e:
        return f"⚠️ Error: {str(e)}"
    
async def background_data_updater(app: Application):
    """
    WORKER: Actualiza I/O y Red en CADA ciclo (cada ~10-12s).
    """
    cycle_count = 0
    
    while True:
        try:
            # --- 1. DATOS LIGEROS (Siempre) ---
            # Con la nueva clase SSH y el 'get_qnap_stats' unificado, esto es instantáneo.
            stats = await get_qnap_stats()
            DATA_CACHE.update(stats)
            DATA_CACHE["fan"] = await get_fan_info_async()
            
            # --- 2. DOCKER (Cada 2 ciclos / ~20s) ---
            # Docker es un poco más pesado de parsear, mejor dejarlo en ciclos pares
            if cycle_count % 2 == 0:
                new_procs = await get_top_processes()
                if new_procs: DATA_CACHE["top_procs"] = new_procs
                
                containers = await get_docker_containers()
                DATA_CACHE["containers"] = containers
                DATA_CACHE["container_stats"] = await get_bulk_container_stats()
                
                # --- Lógica Handbrake (Copiada igual) ---
                hb_active = False
                for c in containers:
                    if c['name'] == HANDBRAKE_NAME and c['state'] == 'running':
                        hb_active = True
                        break
                
                if hb_active:
                    prog_text = await get_handbrake_progress()
                    queue = await get_handbrake_queue_count()
                    DATA_CACHE["handbrake_queue"] = queue
                    
                    should_hide = False
                    if queue == 0:
                        try:
                            clean_val = prog_text.replace("🔨", "").replace("%", "").strip()
                            if float(clean_val) > 99.0: should_hide = True
                        except: pass
                    
                    if should_hide: DATA_CACHE["handbrake_prog"] = ""
                    else: DATA_CACHE["handbrake_prog"] = prog_text
                else:
                    DATA_CACHE["handbrake_prog"] = ""
                    DATA_CACHE["handbrake_queue"] = 0

            # --- 3. I/O y RED (AHORA SIEMPRE) ---
            # Ya no filtramos por cycle_count. Se ejecuta en cada vuelta.
            
            # Mide velocidad de red (Tarda 1s)
            DATA_CACHE["net"] = await get_network_speed_async()
            
            # Mide velocidad de disco (Tarda 1s)
            DATA_CACHE["disk_io"] = await get_disk_io_async()
            
            # Datos estáticos (Rápido)
            DATA_CACHE["disk_list"] = await get_disk_usage()
            DATA_CACHE["uptime"] = await get_uptime()
            DATA_CACHE["ssd_cache"] = await get_ssd_cache_stats()

            DATA_CACHE["last_update"] = datetime.now()
            
            # --- Lógica Ventilador ---
            if app.bot_data.get('fan_script_mode'):
                await check_script_fan_logic_async(app)

        except Exception as e:
            logger.error(f"⚠️ Error parcial en Worker: {e}")
            # Si falla, espera un poco menos para reintentar
            await asyncio.sleep(5)
        
        cycle_count += 1
        # Espera base de 10s. 
        # Frecuencia real de actualización = 10s + 2s (lags de medición) = 12s
        await asyncio.sleep(10)

async def check_script_fan_logic_async(obj):
    """Lógica automática de ventilación (Versión Async)."""
    try:
        temp_str = DATA_CACHE.get("temp", "N/A")
        if temp_str == "N/A": return
        temp = float(temp_str)
        
        target = 30
        if temp >= 90: target = 100
        elif temp >= 75: target = 85
        elif temp >= 70: target = 50
        
        current_info = DATA_CACHE.get("fan", {})
        
        if current_info.get('mode') == 'Manual' and current_info.get('val') == target:
            return

        logger.warning(f"🧠 Script Fan: {temp}°C -> {target}%")
        await set_fan_control(0, target)
        
        DATA_CACHE["fan"] = {'val': target, 'mode': 'Manual', 'text': f"🛠️ {target}% (Manual)"}
        
    except Exception: pass

# ==========================================
# 🖥️ MENÚS (CACHEADOS - 0 LAG)
# ==========================================

def build_disk_menu_text(report_text):
    # 1. Resumen de espacio (leído de caché)
    disk_list = DATA_CACHE.get('disk_list', [])
    disk_io = DATA_CACHE.get('disk_io', {})
    
    txt = "🕵️ <b>INSPECTOR DE DISCOS</b>\n"
    txt += f"🕒 Reporte generado: {datetime.now().strftime('%H:%M:%S')}\n"
    txt += "─────────────────────────\n"
    
    # Lista de discos y su actividad actual global
    for dev, speed in disk_io.items():
        nice_name = DISK_MAP.get(dev, dev)
        txt += f"🔹 <b>{nice_name}:</b> {speed}\n"
        
    txt += "─────────────────────────\n"
    txt += "🚨 <b>CULPABLES DETECTADOS (Top Proc):</b>\n\n"
    txt += report_text
    txt += "\n─────────────────────────\n"
    txt += "<i>Pulsa 'Actualizar' para re-escanear (3s).</i>"
    
    return txt

def build_disk_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Actualizar / Re-Escanear", callback_data="disk_scan")],
        [InlineKeyboardButton("🔙 Volver al Inicio", callback_data="refresh")]
    ])

def build_main_text(script_active=False):
    # LEEMOS DIRECTAMENTE DE LA MEMORIA RAM (Instantáneo)
    # Usamos .get() para evitar errores si la caché aún no se ha llenado
    stats = {
        'cpu': DATA_CACHE.get('cpu', 0),
        'ram': DATA_CACHE.get('ram', 0),
        'temp': DATA_CACHE.get('temp', 'N/A'),
        'gpu': DATA_CACHE.get('gpu'),
        'gpu_mhz': DATA_CACHE.get('gpu_mhz')
    }
    
    net_speed = DATA_CACHE.get('net', "⏳ Iniciando...")
    top_procs = DATA_CACHE.get('top_procs', [])
    disk_list = DATA_CACHE.get('disk_list', [])
    uptime = DATA_CACHE.get('uptime', "--")
    disk_io = DATA_CACHE.get('disk_io', {})
    timestamp = datetime.now().strftime("%H:%M:%S")

    # --- Info Fan ---
    fan_info = DATA_CACHE.get('fan', {'text': 'N/A', 'val': 0})
    if script_active:
        fan_display = f"🧠 <b>{fan_info.get('val', '--')}% (Script)</b>"
    else:
        fan_display = f"<b>{fan_info['text']}</b>"
    
    emo_cpu = get_load_emoji(stats['cpu'])
    emo_ram = get_load_emoji(stats['ram'])
    
    if stats['gpu'] is not None:
        emo_gpu = get_load_emoji(stats['gpu'])
        gpu_text = f"🎞️ GPU: {emo_gpu} {stats['gpu']:.1f}% ({stats['gpu_mhz']:.0f} MHz)"
    else:
        gpu_text = "🎞️ GPU: ⚪ N/A"

    # --- INFO CACHÉ NVMe ---
    cache_data = DATA_CACHE.get('ssd_cache', {})
    cache_text = ""
    if cache_data and cache_data.get('pct', 0) > 0:
        bar_cache = draw_bar(cache_data['pct'], length=8)
        hits_m = cache_data.get('hits', 0) / 1_000_000
        cache_text = (
            f"🚀 <b>ACELERACIÓN DE CACHÉ</b>\n"
            f"▫️ Uso: {bar_cache}\n"
            f"▫️ Sirviendo a: 💿 <b>{cache_data.get('servido', '--')}</b>\n"
            f"▫️ Capacidad: {cache_data.get('capacidad', '--')} (10% OP)\n"
            f"🎯 Hits: {hits_m:.1f}M aciertos\n"
            f"─────────────────────────\n"
        )

    # ... (dentro de build_main_text) ...

    # --- SECCIÓN DISCOS ---
    # --- SECCIÓN DISCOS ---
    disks_text = ""
    if disk_list:
        disks_text = "💽 <b>ALMACENAMIENTO:</b>\n"
        
        # 1. PRIMERO: Bucle de capacidades (Volúmenes Lógicos)
        for d in disk_list:
            bar_disk = draw_bar(d['pct'], length=8) 
            disks_text += f"▫️ {d['name']}: {d['pct']}% ({d['used']} / <b>{d['free']}</b>)\n{bar_disk}\n"
        
        
    # 2. SEGUNDO: Actividad I/O (LIMPIA Y ORDENADA)
    # ---------------------------------------------
    
    disks_text += "─────────────────────────\n"
    disks_text += "🚦 <b>Actividad I/O:</b>\n"

    # --- A. MONITOR RAM (Calculamos totales) ---
    r_dirty = DATA_CACHE.get('ram_dirty', 0)
    total_write_speed = 0.0
    
    # Calculamos la velocidad total sumando los datos crudos
    for s in disk_io.values():
        try:
            if "⬆️" in s:
                val = s.split("⬆️")[1].split()[0]
                total_write_speed += float(val)
        except: pass
        
    disks_text += f"  🧠 <b>RAM Cache:</b> 📥{r_dirty:.0f}MB | 📤{total_write_speed:.0f} MB/s\n"

    # --- B. LISTA DE DISCOS (Limpieza visual) ---
    all_devs = set(DISK_MAP.keys()) | set(disk_io.keys())
    disk_rows = []

    for dev in all_devs:
        # Valores por defecto (Formato limpio R/W)
        clean_display = "R:0.0 W:0.0 MB/s | ⚪ 0%"
        sort_val = -1.0 
        
        if dev in disk_io:
            raw_text = disk_io[dev] # Viene con flechas: "⬇️10.0 ⬆️5.0 MB/s..."
            try:
                # Troceamos el texto para quitar los emojis y reconstruirlo
                parts = raw_text.split()
                # parts[0] es '⬇️10.0', parts[1] es '⬆️5.0'
                r_val = parts[0].replace("⬇️", "")
                w_val = parts[1].replace("⬆️", "")
                
                # El resto de la cadena ("MB/s | 🟢 20%")
                rest = " ".join(parts[2:])
                
                # RECONSTRUIMOS SIN FLECHAS
                clean_display = f"R:<b>{r_val}</b> W:<b>{w_val}</b> {rest}"
                
                # Calculamos valor para ordenar
                sort_val = float(r_val) + float(w_val)
            except:
                # Si falla el parseo, usamos el original pero reemplazando a lo bruto
                clean_display = raw_text.replace("⬇️", "R:").replace("⬆️", "W:")
                sort_val = 0.0
        
        nice_name = DISK_MAP.get(dev, dev)
        if len(nice_name) > 20: nice_name = nice_name[:20]
        
        disk_rows.append({
            'sort': sort_val,
            'text': f"  🔹 <b>{nice_name}:</b> {clean_display}"
        })

    # Ordenar por actividad (mayor arriba)
    disk_rows.sort(key=lambda x: x['sort'], reverse=True)

    for row in disk_rows:
        disks_text += row['text'] + "\n"

    disks_text += "─────────────────────────\n"

    procs_text = ""
    if top_procs:
        procs_text = "👹 <b>TOP PROCESOS:</b>\n" + "\n".join(top_procs) + "\n\n"

    text = (
        f"📦 <b>QNAP</b> | 🕒 {timestamp} | 🆙 {uptime}\n"
        f"🌡️ {stats['temp']}°C | 💨 Fan: {fan_display}\n"
        f"🌐 RED: {net_speed}\n"
        f"─────────────────────────\n"
        f"⚙️ CPU: {emo_cpu} <b>{stats['cpu']:.1f}%</b>   "
        f"🧠 RAM: {emo_ram} <b>{stats['ram']:.1f}%</b>\n"
        f"{gpu_text}\n"
        f"─────────────────────────\n"
        f"{cache_text}"
        f"{disks_text}"
        f"{procs_text}"
    )

    # --- DOCKER (Desde Caché) ---
    containers = DATA_CACHE.get('containers', [])
    if not containers:
        text += "⚠️ Docker desconectado o vacío."
        return text

    running = [c for c in containers if c['state'] == 'running']
    stopped = [c for c in containers if c['state'] != 'running']
    
    bulk_stats = DATA_CACHE.get('container_stats', {})

    if running:
        text += "<b>ACTIVOS:</b>\n"
        for c in running:
            name = c['name']
            s = bulk_stats.get(name, {'cpu': '--', 'mem': '--'})
            
            extra_info = ""
            if name == HANDBRAKE_NAME:
                parts = []
                # Leemos datos directos de caché, ya calculados por el worker
                prog = DATA_CACHE.get('handbrake_prog', "")
                queue = DATA_CACHE.get('handbrake_queue', 0)
                
                if prog: parts.append(prog)
                if queue > 0: parts.append(f"📥 {queue}")
                if parts: extra_info = " | " + " | ".join(parts)
            
            short_name = name[:15]
            text += f"🟢 {short_name} <code>{s['cpu']} {s['mem']}</code>{extra_info}\n"
    
    if stopped:
        text += "\n<b>DETENIDOS:</b>\n"
        for c in stopped:
            text += f"🔴 {c['name'][:20]}\n"

    return text

def build_fan_menu_text():
    info = DATA_CACHE.get('fan', {'text': 'N/A'})
    return (
        f"💨 <b>CONTROL DE VENTILADOR</b>\n"
        f"──────────────────\n"
        f"Estado actual: <b>{info['text']}</b>\n\n"
        f"<i>Nota: Si activas '🧠 Script', yo controlaré la velocidad según la temperatura CPU.</i>"
    )

def build_fan_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🤖 QNAP Auto", callback_data="set_fan_auto"),
            InlineKeyboardButton("🧠 Script Bot", callback_data="set_fan_script")
        ],
        [
            InlineKeyboardButton("Manual 30%", callback_data="set_fan_manual|30"),
            InlineKeyboardButton("50%", callback_data="set_fan_manual|50"),
            InlineKeyboardButton("85%", callback_data="set_fan_manual|85"),
            InlineKeyboardButton("🚀 100%", callback_data="set_fan_manual|100"),
        ],
        [InlineKeyboardButton("🔙 Volver al Inicio", callback_data="refresh")]
    ])

def build_main_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 Botones Contenedores", callback_data="menu_containers")],
        [
            InlineKeyboardButton("💨 Ventilador", callback_data="menu_fan"),
            InlineKeyboardButton("🕵️ Monitor I/O", callback_data="disk_scan") # <--- Botón Nuevo
        ]
    ])

def build_containers_keyboard():
    # Este genera la rejilla de botones de los dockers (antiguo menú principal)
    containers = DATA_CACHE.get('containers', [])
    keyboard = []
    row = []
    
    for c in containers:
        icon = "🟢" if c['state'] == "running" else "🔴"
        btn_text = f"{icon} {c['name']}"
        row.append(InlineKeyboardButton(btn_text, callback_data=f"view|{c['id']}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row: keyboard.append(row)
    
    # Botón para volver al menú limpio
    keyboard.append([InlineKeyboardButton("🔙 Volver al Menú Principal", callback_data="refresh")])
    return InlineKeyboardMarkup(keyboard)

def build_detail_keyboard(container_id):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▶️ Start", callback_data=f"act|start|{container_id}"),
            InlineKeyboardButton("⏹️ Stop", callback_data=f"act|stop|{container_id}"),
            InlineKeyboardButton("🔄 Restart", callback_data=f"act|restart|{container_id}")
        ],
        # Al volver, vamos a la lista de botones de contenedores, no al inicio
        [InlineKeyboardButton("🔙 Volver a la lista", callback_data="menu_containers")]
    ])




def build_detail_keyboard(container_id):
    # Enviamos el ID en las acciones (act|start|a1b2c3d4...)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("▶️ Start", callback_data=f"act|start|{container_id}"),
            InlineKeyboardButton("⏹️ Stop", callback_data=f"act|stop|{container_id}"),
            InlineKeyboardButton("🔄 Restart", callback_data=f"act|restart|{container_id}")
        ],
        [InlineKeyboardButton("🔙 Volver", callback_data="refresh")]
    ])


async def build_detail_text(container_id):
    # 1. Inspect
    cmd_info = f'{DOCKER_BIN} inspect --format "{{{{.Name}}}}|{{{{.State.Status}}}}" {container_id}'
    info = await ssh.exec(cmd_info)
    
    real_name = container_id[:12]
    status = "unknown"
    if info and "|" in info:
        try:
            r_name, r_status = info.split("|")
            real_name = r_name.strip().lstrip("/")
            status = r_status.strip()
        except: pass

    # 2. Stats
    cpu_str, mem_str = "0%", "0B"
    if "running" in status:
        cpu_str, mem_str = await get_container_stats_single(container_id)
        
    # 3. Logs
    logs = await get_container_logs(container_id)
    if not logs: logs = "Sin logs."
    
    clean_logs = re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])', '', logs)
    clean_logs = html.escape(clean_logs)
    if len(clean_logs) > 1000: clean_logs = "..." + clean_logs[-1000:]

    return (
        f"🐳 <b>{real_name}</b>\n"
        f"ID: <code>{container_id[:12]}</code>\n"
        f"Estado: <b>{status.upper()}</b>\n"
        f"Uso: CPU {cpu_str} | RAM {mem_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"📜 <b>Logs remotos:</b>\n"
        f"<pre>{clean_logs}</pre>"
    )



# ==========================================
# 🎮 HANDLERS & ARRANQUE
# ==========================================

async def apply_kernel_optimizations():
    """Aplica optimización de RAM para descargas al iniciar el bot."""
    # Comandos para priorizar RAM sobre Disco
    commands = [
        "sysctl -w vm.dirty_bytes=0",
        "sysctl -w vm.dirty_background_bytes=0",
        "sysctl -w vm.dirty_background_ratio=10",
        "sysctl -w vm.dirty_ratio=40"
    ]
    full_cmd = " && ".join(commands)
    
    try:
        # Usamos la instancia global 'ssh'
        logger.warning("🚀 Aplicando optimización de Kernel (Dirty Ratio)...")
        await ssh.exec(full_cmd)
    except Exception as e:
        logger.error(f"❌ Error optimizando Kernel: {e}")

async def post_init(app: Application):
    """Arranca el Worker de fondo y restaura la monitorización."""
    
    # 1. LANZAR OPTIMIZACIÓN (Como tarea independiente)
    asyncio.create_task(apply_kernel_optimizations())

    # 2. LANZAR WORKER DE DATOS (Tu código original)
    asyncio.create_task(background_data_updater(app))
    
    if 'panel_chat_id' in app.bot_data and 'panel_message_id' in app.bot_data:
        cid = app.bot_data['panel_chat_id']
        mid = app.bot_data['panel_message_id']
        print(f"🔄 Restaurando panel en Chat {cid}...")
        
        app.job_queue.run_repeating(
            auto_refresh_job, 
            interval=12,
            first=2, 
            data={'chat_id': cid, 'message_id': mid}, 
            name="auto_refresh",
            job_kwargs={'max_instances': 2} 
        )

async def auto_refresh_job(context: ContextTypes.DEFAULT_TYPE):
    """SOLO PINTA. Versión blindada contra 'fantasmas' de navegación."""
    
    # --- 1. Detectar origen (Automático vs Manual) ---
    if context.job:
        job_data = context.job.data
        chat_id = job_data.get('chat_id')
        message_id = job_data.get('message_id')
    else:
        chat_id = context.bot_data.get('panel_chat_id')
        message_id = context.bot_data.get('panel_message_id')

    if not chat_id or not message_id: return
    
    target_status = context.bot_data.get('status', 'MAIN')
    is_script_mode = context.bot_data.get('fan_script_mode', False)

    try:
        text, kb = None, None

        # CASO 1: Menú Principal (Texto completo + 2 Botones)
        if target_status == 'MAIN':
            text = build_main_text(is_script_mode) 
            kb = build_main_keyboard()

        # CASO 2: Menú Botones Dockers (Texto completo + Rejilla botones)
        elif target_status == 'CONTAINERS_MENU':
            text = build_main_text(is_script_mode)
            kb = build_containers_keyboard()

        elif target_status == 'FAN_MENU':
            text = build_fan_menu_text()
            kb = build_fan_keyboard()
        
        elif target_status == 'DISK_MENU':
            # Recuperamos el último reporte guardado en memoria
            report = context.bot_data.get('disk_report', "⏳ Esperando primer escaneo...")
            text = build_disk_menu_text(report)
            kb = build_disk_keyboard()
            
        elif target_status == 'DOCKER_VIEW':
            did = context.bot_data.get('current_docker_id')
            if did:
                text = await build_detail_text(did)
                kb = build_detail_keyboard(did)

        # --- 3. CHECK DE SEGURIDAD (CRÍTICO) ---
        # Antes de enviar nada, miramos si el usuario ha cambiado de menú
        # mientras el bot estaba "pensando" (ej. esperando al SSH).
        current_real_status = context.bot_data.get('status', 'MAIN')
        
        if target_status != current_real_status:
            # ¡El usuario se ha movido! Abortamos para no machacarle la pantalla.
            return

        # Si seguimos en la misma pantalla, enviamos.
        if text:
            last_text = context.bot_data.get('last_sent_text', '')
            if text != last_text:
                try:
                    await context.bot.edit_message_text(
                        chat_id=chat_id, message_id=message_id, 
                        text=text, reply_markup=kb, parse_mode="HTML"
                    )
                    context.bot_data['last_sent_text'] = text
                except BadRequest: pass

    except Exception as e:
        pass
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await restricted(update): return
    
    msg = await update.message.reply_text("📡 Iniciando Panel 0-Lag...", parse_mode="HTML")
    context.bot_data['panel_chat_id'] = msg.chat_id
    context.bot_data['panel_message_id'] = msg.message_id
    
    # Forzamos una primera actualización visual rápida
    text = build_main_text(context.bot_data.get('fan_script_mode', False))
    kb = build_main_keyboard()
    await context.bot.edit_message_text(chat_id=msg.chat_id, message_id=msg.message_id, text=text, reply_markup=kb, parse_mode="HTML")

    # Limpiamos y arrancamos el refresco visual
    current_jobs = context.job_queue.get_jobs_by_name("auto_refresh")
    for job in current_jobs: job.schedule_removal()

    context.job_queue.run_repeating(
        auto_refresh_job, 
        interval=12, # Subimos a 6s
        first=2, 
        data={'chat_id': msg.chat_id, 'message_id': msg.message_id}, 
        name="auto_refresh",
        job_kwargs={'max_instances': 2} # Permitimos solapamiento
    )

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await restricted(update): 
        await query.answer("⛔")
        return

    data = query.data.split("|")
    action = data[0]

    if action == "menu_containers":
        context.bot_data['status'] = 'CONTAINERS_MENU'
        await query.answer()
        await auto_refresh_job(context)

    # --- ACCIONES RÁPIDAS (Cambio de variable de estado) ---
    if action == "menu_fan":
        context.bot_data['status'] = 'FAN_MENU'
        await query.answer() # Respuesta inmediata
        # Forzamos actualización visual inmediata
        await auto_refresh_job(context) 

    elif action == "refresh": 
        context.bot_data['status'] = 'MAIN'
        await query.answer()
        await auto_refresh_job(context)
    
    elif action == "disk_scan":
        # Avisamos al usuario para que tenga paciencia
        await query.answer("🕵️ Escaneando procesos (3s)...")
        
        # 1. Cambiamos estado visual temporalmente (opcional, o dejamos el anterior)
        context.bot_data['status'] = 'DISK_MENU'
        context.bot_data['disk_report'] = "⏳ <b>Analizando sistema...</b>\nEspera 3 segundos mientras mido la velocidad."
        
        # Forzamos actualización visual rápida para que vea el "Cargando..."
        await auto_refresh_job(context)
        
        # 2. Ejecutamos el análisis PESADO (3 segundos)
        report = await get_heavy_io_processes()
        
        # 3. Guardamos resultado y refrescamos
        context.bot_data['disk_report'] = report
        await auto_refresh_job(context)

    # --- ACCIONES LENTAS (Requieren SSH await) ---
    elif action == "set_fan_script":
        context.bot_data['fan_script_mode'] = True
        await query.answer("🧠 Auto Script: ON")
        # Forzamos chequeo inmediato en el worker (truco: llamar a la logica async)
        await check_script_fan_logic_async(context)
        await auto_refresh_job(context)

    elif action == "set_fan_auto":
        context.bot_data['fan_script_mode'] = False
        await query.answer("Enviando orden...")
        await set_fan_control(1) # async
        await auto_refresh_job(context)

    elif action == "set_fan_manual":
        context.bot_data['fan_script_mode'] = False
        speed = data[1]
        await query.answer(f"Poniendo al {speed}%...")
        await set_fan_control(0, speed) # async
        await auto_refresh_job(context)

    elif action == "view":
        context.bot_data['status'] = 'DOCKER_VIEW'
        context.bot_data['current_docker_id'] = data[1]
        await query.answer()
        # Aquí sí llamamos manualmente porque build_detail_text tarda un poco
        text = await build_detail_text(data[1]) # NECESITAMOS HACER ESTA FUNCIÓN ASYNC
        kb = build_detail_keyboard(data[1])
        try: await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
        except: pass

    elif action == "act":
        sub_act, name = data[1], data[2]
        await query.answer(f"Ejecutando {sub_act}...")
        ok, msg = await control_container(name, sub_act) # async
        await query.answer(msg, show_alert=True)
        # Volver a cargar detalle
        text = await build_detail_text(name)
        kb = build_detail_keyboard(name)
        try: await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
        except: pass



def main():
    my_persistence = PicklePersistence(filepath='qcontrol_data.pickle')
    application = (
        ApplicationBuilder()
        .token(TOKEN)
        .persistence(my_persistence)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(button_handler))

    print("✅ Bot QNAP Async Iniciado.")
    application.run_polling()

if __name__ == "__main__":
    main()
