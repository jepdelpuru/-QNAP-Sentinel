# -QNAP-Sentinel
QNAP-Sentinel: Async Telegram Control &amp; Monitoring Dashboard

🛰️ QNAP-Sentinel
QNAP-Sentinel es un panel de control avanzado basado en Python y Telegram que permite la monitorización y gestión remota de servidores NAS QNAP en tiempo real. A diferencia de otros bots, este sistema está optimizado para funcionar sin latencia (0-Lag) mediante el uso intensivo de asyncio y comunicaciones SSH eficientes.

✨ Características Principales
📊 Monitorización de Recursos en Tiempo Real: Visualización dinámica de carga de CPU, uso de RAM, temperaturas y uptime.

🎞️ Soporte de GPU: Monitorización específica de frecuencia y carga de la GPU (especialmente útil para transcodificación con Intel QuickSync).

🐳 Gestión Completa de Docker: * Listado de contenedores activos y detenidos.

Estadísticas individuales (CPU/RAM).

Control remoto: Start, Stop, Restart y lectura de logs en vivo.

Integración especial con Handbrake para mostrar progreso de compresión y cola de archivos.

💽 Inspector de Almacenamiento e I/O: * Reporte de espacio en volúmenes lógicos y discos externos.

Monitorización de actividad de lectura/escritura (MB/s) por disco.

Detector de "Culpables": Escaneo de procesos que están generando alta carga de I/O en el disco.

Estado de la caché SSD (Hit ratio y uso).

💨 Control de Hardware (Ventiladores):

Cambio entre modos oficiales de QNAP.

🧠 Modo Script: Lógica inteligente que ajusta dinámicamente la velocidad del ventilador según la temperatura de la CPU.

🔌 Monitor de Conexiones: Detección de sesiones activas por Samba (SMB) con resolución de nombres de dispositivos conectados.

🚀 Optimizaciones de Kernel: Aplicación automática de parámetros sysctl para optimizar el manejo de la memoria "dirty RAM", ideal para NAS que gestionan grandes volúmenes de descargas.

🛠️ Tecnologías Utilizadas
Lenguaje: Python 3.10+

Framework de Bot: python-telegram-bot (v20.x+)

Comunicación: Paramiko (SSH) con lógica de reintento robusta.

Concurrencia: Asyncio para evitar bloqueos en la interfaz de usuario durante tareas pesadas.

Persistencia: PicklePersistence para mantener el estado del bot tras reinicios.

🚀 Instalación Rápida
Clona el repositorio:

Bash

git clone https://github.com/tu-usuario/qnap-sentinel.git
Instala las dependencias:

Bash

pip install python-telegram-bot paramiko
Configura tus credenciales: Edita las variables en el script scontrolnap.py (Host, Puerto, Usuario, Password y Token de Telegram).

Ejecuta el bot:

Bash

python scontrolnap.py
📋 Requisitos en el NAS
Tener habilitado el acceso SSH.

(Opcional) Container Station instalado para la gestión de Docker.

(Opcional) intel-gpu-tools en un contenedor si se desea monitorizar la GPU.

Aviso de Seguridad: Este bot maneja credenciales sensibles. Se recomienda encarecidamente el uso de variables de entorno para las contraseñas y asegurar el acceso al bot mediante el ADMIN_ID configurado.
