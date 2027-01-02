# Arduino MCU Bridge 2

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![OpenWrt](https://img.shields.io/badge/OpenWrt-25.12.7-00B5E2?logo=openwrt)](https://openwrt.org/releases/25.12.7)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/downloads/release/python-3130/)
[![C++ Standard](https://img.shields.io/badge/C%2B%2B-20%20%28Bazel%29-00599C?logo=cplusplus)](https://isocpp.org/)
[![Cryptography](https://img.shields.io/badge/Cryptography-HMAC--SHA256-informational)](https://www.rfc-editor.org/rfc/rfc2104)

> **Estado de certificación:** Las referencias SIL-2/FIPS describen objetivos de diseño, algoritmos y pruebas del proyecto. Este repositorio no acredita certificación SIL-2 ni validación FIPS 140-3.

**MCU Bridge 2 es un reemplazo moderno, robusto y agnóstico de hardware para el sistema Bridge original.**

Este proyecto re-imagina la comunicación entre el microcontrolador (MCU) y el procesador Linux (MPU) en dispositivos OpenWrt, reemplazando la antigua solución basada en `python-bridge` por un daemon asíncrono y un protocolo RPC binario eficiente.

## Características Principales

- **Límites configurables:** Los buffers internos de consola y mailbox se pueden ajustar vía UCI (`console_queue_limit_bytes`, `mailbox_queue_limit`, `mailbox_queue_bytes_limit`) para prevenir desbordes. Se incluyen límites estrictos como `pending_pin_request_limit`, `file_write_max_bytes` y `file_storage_quota_bytes`.
- **Control de Flujo (Backpressure) en la Nube:** Regulación mediante colas de telemetría y backpressure en el canal Pigweed RPC sobre HDLC/TLS 1.3.
- **Respuestas correladas sobre Pigweed RPC:** El transporte bidireccional `pw_rpc` correlaciona de forma nativa peticiones y respuestas mediante identificadores estables (`call_id`).
- **Diseño orientado a seguridad funcional:** Los targets de firmware de producción en Bazel usan C++20 con abstracciones upstream de Pigweed y almacenamiento acotado; la compatibilidad de sketches Arduino CLI se valida por separado. Esto no constituye una certificación SIL-2.
- **Protección del enlace:** Con un secreto compartido configurado, `LinkSync` autentica ambos extremos con HMAC-SHA256 y deriva claves direccionales mediante HKDF-SHA256. Tras la sincronización, los payloads HDLC de RPC, consola y logs usan ChaCha20-Poly1305 con contadores monotónicos por dirección y sesión. Esto rechaza repetición y reordenamiento dentro de una sesión y, gracias al nonce aportado por el MCU con época persistida (ADR-0005), evita reutilizar claves tras un `LinkReset` o reinicio. `LinkReset` es un control plaintext explícito (puede forzar resincronización, no leer ni inyectar datos).
- **Protección de Flash:** el arranque se bloquea si `cloud_spool_dir` no está en RAM (`/tmp`) o si `file_system_root` está fuera de `/srv/mcubridge`, `/mnt` o RAM, salvo `allow_non_tmp_paths` ([ADR-0007](architecture/decisions/0007-cloud-eeprom-access-and-persistent-storage.md)).

### Novedades (noviembre 2026 — v2.8.9 Pigweed Migration)

- **Migración Integral del Enlace Serie y RPC a Google Pigweed (`pw_hdlc` + `pw_rpc`)**:
  - **Framing y Multiplexación `pw_hdlc`**: Sustitución completa del framing legacy COBS/R y `RpcEnvelope` por tramas UI de `pw_hdlc` (`0x7E`, CRC-32 IEEE 802.3 FCS) multiplexando 3 canales lógicos sobre un único enlace físico: Canal `1` (`HDLC_ADDRESS_RPC` para `pw_rpc`), Canal `2` (`HDLC_ADDRESS_LOG` para logs tokenizados) y Canal `3` (`HDLC_ADDRESS_CONSOLE` para el stream transparente de consola).
  - **Motor `pw_rpc` Upstream en MCU (`pw::rpc::Server`, `pw::rpc::Client`, `pw::rpc::Channel` y Bazel target `//tools/protocol:mcu_wire_nanopb_rpc`) y MPU (`PW_SERVICES`)**: El MCU registra 6 servicios servidor generados por Bazel target `//tools/protocol:mcu_wire_nanopb_rpc` (`rpc::pb::pw_rpc::nanopb::<Service>::Service`) en `pw::rpc::Server` (`GpioRpcService`, `SystemRpcService`, `ClockSyncRpcService`, `SpiRpcService`, `FileSystemRpcService`, `MailboxRpcService`). `ProcessService` y `DataStoreService` proveen contratos cliente (`rpc::pb::pw_rpc::nanopb::<Service>::Client`) para solicitudes iniciadas por el MCU hacia Linux; no son servicios servidor registrados en el MCU. Python usa `PW_SERVICES` (`pw_rpc.descriptors.Services`) y `pw_rpc.packets` para los 8 contratos.
  - **Streaming Server-Side de Pines (`rpc.pb.GpioService/SubscribePins`)**: Notificaciones asíncronas `PinUpdateEvent` emitidas mediante `pw::rpc::NanopbServerWriter` / paquetes `SERVER_STREAM`.
  - **Reloj Monótono Atómico (`pw::chrono::SystemClock`) y Logs Tokenizados (`pw::log` + `pw_tokenizer`)**: Integración de `pw::chrono::SystemClock::now()` y `pw::log::SetLogSink` en `BridgeClass`, con decodificación de diagnósticos tokenizados mediante `pw_tokenizer.Detokenizer` en el daemon Linux.

### Novedades (septiembre 2026)

- **Ecosistema Determinista de Máquinas de Estado (`python-statemachine`) (v2.8.7)**:
  - **Handshake FSM**: Erradicación de código de pegamento y dispatch manual; `SerialHandshakeManager` actúa como listener nativo con hooks directos (`on_enter_synchronized`, `on_exit_synchronized`, `after_transition`).
  - **Link Connection FSM (`LinkConnectionMachine`)**: Gestión fuertemente tipada de estados de conexión física (`disconnected`, `connected`, `synchronized`) con transiciones idempotentes que previenen desalineaciones en reconexiones serie.
  - **Subprocess Lifecycle FSM (`ProcessMachine`)**: Supervisión formal del ciclo de vida de procesos asíncronos (`spawning` -> `running` -> `terminating` -> `exited`) con tolerancia a eventos concurrentes sin transición (`allow_event_without_transition`).
  - **Cloud Gateway Session Lifecycle**: Rastreo de sesiones Pigweed RPC en el Gateway C++ (`mcubridge-gateway-cpp`) con autenticación mTLS 1.3 y validación de identidad SPIFFE URI SAN.
- **Resiliencia y Reintentos Declarativos Asíncronos (`tenacity`) (v2.8.7)**:
  - Adopción universal de `AsyncRetrying` y `Retrying` en el transporte serie, handshake criptográfico, reconexiones UBUS, sesiones cloud y tareas supervisadas del daemon (`_run_supervised_task`) con backoff exponencial y jitter, erradicando bucles manuales de espera y timeouts ad-hoc.
- **I/O de archivos sin bloquear el event loop y transferencia por bloques**:
  - Las rutas se resuelven con `pathlib.Path`; lecturas, escrituras, eliminación y cuotas se ejecutan mediante `asyncio.to_thread`.
  - Los archivos locales enviados al MCU se leen en bloques acotados y conservan el terminador vacío del protocolo, reduciendo el pico de RAM.
  - Las respuestas recibidas del MCU se acumulan en un `bytearray` y se convierten a `bytes` una sola vez al completar la respuesta unary.
  - Expansión de primitivas transaccionales y de diccionario en la caché transaccional `LmdbCache` (`get`, `setdefault`, `pop`, `clear`).
- **Integración Nativa de OpenWrt UBUS (v2.8.6)**: Integración completa de UBUS (`ubus call mcubridge ...`) a través del daemon, vistas LuCI JavaScript (`status.js`, `capabilities.js`, `webui.js`), scripts de sistema (`pin_rest_cgi.py`, `mcubridge_file_push.py`) y herramientas de diagnóstico (`audit_bridge_status.py --ubus`). Proporciona una interfaz local directa de ultra-baja latencia (< 2 ms) para control de pines GPIO, buzón, datastore transaccional LMDB, transferencia de archivos y ejecución/gestión de procesos.
- **Resiliencia de Vistas LuCI y Fallback Atómico Frente a Sesiones RPC (v2.8.7)**: Mitigación del defecto upstream en la librería C `python-ubus` ante la inyección automática del parámetro `ubus_rpc_session` por `uhttpd-mod-ubus`. Las vistas LuCI (`status.js` y `capabilities.js`) incorporan validación estricta de respuestas y fallback automático hacia el snapshot atómico `/tmp/mcubridge_status.json` a través de la API nativa en C de `rpcd` (`fs.read`), garantizando telemetría en tiempo real sin bloqueos ni códigos de error crudos en la interfaz web.
- **Inspección Segura y No Bloqueante de Descriptores en Arranque (`S10boot`) (v2.8.7)**: Reemplazo integral de escaneos bloqueantes de contenido (`grep -l`) en `/proc/*/fd/*` por inspección directa de metadatos de enlaces simbólicos (`ls -l | awk`) en `mcubridge.init` y `99-mcubridge-disable-askconsole`. Elimina los bloqueos del script `S10boot` originados al intentar leer descriptores asociados a puertos serie bloqueantes (`/dev/ttyS1`, `/dev/ttyATH0`), garantizando la inicialización fluida de los servicios de red y de sistema.
- **Paridad y Robustez en Emulación Hardware QEMU / Malta MIPS (v2.8.7)**: Configuración obligatoria del parámetro `rw` en la línea de comando del kernel QEMU (`root=/dev/sda rw console=ttyS0`) para garantizar la persistencia de sockets, PIDs y configuraciones UCI. Se establecen pautas de sincronización temporal para emulación de hardware con convertidores USB-serie físicos frente a la ausencia de conmutación de línea DTR y la ventana acootada de seguridad SIL-2 (`SYNC_TIMEOUT_MS = 30000ms`).
- **Worker Thread Dedicado para UBUS y Cero Overhead de CPU (v2.8.7)**:
  - Desacoplamiento completo del bucle de eventos UBUS en un hilo de trabajo dedicado (`threading.Thread(name="ubus-worker", daemon=True)`) con llamadas bloqueantes en kernel (`ubus.loop(250)`). Las corutinas asíncronas se despachan thread-safe al bucle principal de asyncio mediante `asyncio.run_coroutine_threadsafe`, reduciendo el uso de CPU de 90% a 0% en reposo sobre procesadores embebidos mononúcleo (MIPS 24Kc).
- **Handler CGI/WSGI (`pin_rest_cgi.py`) y Controlador LuCI Ucode (`mcubridge.uc`)**:
  - Control de pines vía `/www/cgi-bin/mcubridge-pin` (`pin_rest_cgi.py`) y controlador nativo LuCI Ucode (`/usr/share/ucode/luci/controller/admin/mcubridge.uc`), delegando directamente a `ubus` (`mcubridge.digital_write`) con validación estricta de pin, método `POST` y estado.
- **Paridad Universal de Sesiones LuCI JSON-RPC (`ubus_rpc_session`) (v2.8.7)**:
  - Registro automático del parámetro `ubus_rpc_session: STRING` en las firmas de todos los métodos de `UbusService`. Resuelve la incompatibilidad con `uhttpd-mod-ubus` y la estricta validación de argumentos de `python-ubus`, erradicando el error `UBUS_STATUS_INVALID_ARGUMENT = 2` en interfaces LuCI JavaScript.
- **Conducción Activa Hardware GPIO en Firmware MCU (v2.8.7)**:
  - Garantía en `BridgeClass::_handleDigitalWrite` de configuración `pinMode(pin, OUTPUT)` previa a la ejecución de `digitalWrite`, asegurando una conmutación lógica activa a 5V/3.3V y evitando que pines no inicializados activen resistencias de pull-up débiles.
- **Cobertura de pruebas (métrica histórica del proyecto, v2.8.7)**:
  - Se reportaron **96.6% de ramas** y **99.0% de líneas** para `test_bridge_edge_paths.cpp`. Estas cifras dependen del commit y la configuración de ejecución; no son un umbral de certificación SIL-2.
- **Gestión Unificada de Procesos con `psutil`**: Reemplazo de toda la gestión manual de `/proc/self/status`, señales y llamadas a `os.killpg` por `psutil`, garantizando la terminación determinista y en cascada de subprocesos y medición precisa de memoria RSS/VMS.
- **Controlador Nativo Ucode en LuCI (`mcubridge.uc`)**: Eliminación de ejecuciones de shell `popen()`, despachando el control de hardware directamente mediante llamadas C a `ubus.connect().call('mcubridge', ...)`.

### Novedades (agosto 2026)

- **Soporte Nativo Inalámbrico (WiFi TCP & Bluetooth SPP/BLE) (v2.8.5)**: Expansión del transporte a enlaces inalámbricos transparentes. Se implementa `AsyncTcpConnection` y detección automática de prefijos de red (`tcp://`, `wifi://`, `socket://`) en el Linux MPU daemon, junto con ejemplos de referencia en Arduino (`BridgeWiFi.ino` y `BridgeBluetooth.ino`). Mantiene idéntica máquina de estados, framing `pw_hdlc` (CRC-32 FCS) y autenticación sobre sockets de red.
- **Actualización Nanopb 0.4.9.3 & Deserialización Estática Zero-Copy (`pb_decode_noinit`)**: Migración de todo el ecosistema C++ y herramientas de generación a la versión oficial Nanopb 0.4.9.3, adoptando `pb_decode_noinit` para eliminar limpiezas `memset` redundantes en estructuras estáticas pre-inicializadas.
- **Soporte TLS 1.3 Nativo para Enlace Cloud Gateway**: Configuración determinista de contextos SSL (`ssl.create_default_context`) delegando la reanudación y gestión de tickets de sesión TLS 1.3 de forma transparente en OpenSSL y el módulo estándar `ssl`.
- **Topología Canónica de Tópicos Cloud & Cero Backward (v2.8.8)**: Estandarización estricta de rutas en `{prefix}/{req|res|evt}/{method}` y `devices/{device_id}/{req|res|evt}/{method}`, erradicando prefijos heterogéneos y ramas de compatibilidad legacy.
- **Suite Unificada de Benchmarks & Memory Profiling (`tools/profiling/benchmark_performance.py`)**: Ejecuta microbenchmarks host-side de framing HDLC, primitivas AEAD de Python, Protobuf y LMDB. Reporta RSS/VMS y asignaciones trazadas del proceso Python. Los valores dependen del runner y no representan latencia/rendimiento AVR, SRAM del MCU ni WCET.

### Novedades (julio 2026)

- **Enlace con la Nube**: El daemon y el Cloud Gateway utilizan stubs tipados generados desde contratos Protobuf y Pigweed RPC sobre HDLC mTLS 1.3 con SPIFFE SANs.
- **Exclusión de Archivos Autogenerados**: Los archivos autogenerados de gRPC y Protobuf (`*_grpc.py` y `*_pb2.py`) han sido excluidos formalmente de las validaciones estáticas de tipos y linters en `pyproject.toml`, e incorporados al archivo `.gitignore`.
- **Consolidación de RPC en Cloud Gateway & Eliminación de Sockets UNIX (v2.8.5)**: Reemplazo integral de los sockets UNIX locales para clientes por el servicio Pigweed RPC `GatewayControl` en el Cloud Gateway C++ centralizado (`mcubridge-gateway-cpp`), con resolución estrictamente explícita de dispositivo (`target_device_id`). Los clientes externos y herramientas CLI interactúan a través de `pw_rpc` tipado sobre HDLC/mTLS hacia el Gateway, mientras que el IPC local en OpenWrt Linux MPU se resuelve de forma nativa a través de UBUS (`ubus call mcubridge ...`).
- **Exclusión de Directorios Temporales**: Optimización del linter (`black`/`ruff`) excluyendo `.tmp_tests` para evitar bloqueos e inconsistencias durante compilaciones concurrentes y ejecuciones de tests E2E.

### Novedades (junio 2026)

- **Migración Integral a Protobuf (v2.8.5)**: Las estructuras de telemetría, métricas y políticas de seguridad han sido migradas íntegramente de `msgspec` a **Protobuf + Nanopb**. Esto establece una Fuente Única de Verdad (SSOT) en los esquemas bajo `tools/protocol/`, garantizando una consistencia binaria absoluta y reduciendo el overhead de procesamiento en el MPU.
- **Optimización de Despacho (Switch-based)**: El despacho de comandos en el MCU se ha refactorizado a una estructura `switch` optimizada sobre punteros a métodos, reduciendo el consumo de RAM respecto a las tablas de salto estáticas previas.
- **De-bloating de Flash (MCU)**: Consolidación de instanciaciones de Nanopb en archivos `.cpp` para evitar la duplicación de símbolos en el firmware, maximizando el espacio libre en MCUs con recursos limitados.

### Novedades (marzo 2026)

- **Unificación de Componentes (Shell + Process):** Eliminación de la capa redundante `ShellComponent`. Toda la lógica de comandos shell/consola vía gRPC/IPC ha sido absorbida por el **ProcessComponent**, centralizando la gestión de PIDs, concurrencia y políticas de seguridad en un solo módulo determinista.
- **Serialización protobuf/nanopb:** Todos los payloads RPC se definen en los esquemas Protobuf modulares y se serializan como **protobuf**: clases `Packet` generadas en Python y structs `rpc::payload::*` sobre nanopb en C++.
- **Soporte PWM (Analog Write):** Implementación completa de `analog_write()` en el cliente Python, permitiendo el control de actuadores y regulación de potencia vía sockets locales e IPC.
- **Validación E2E Analógica:** Los tests de integración ahora cubren lecturas y escrituras analógicas de forma nativa.

### Novedades (febrero 2026)

- **Despacho en MCU:** Implementación de tablas de salto para comandos de sistema, GPIO, Mailbox y Process, diseñada para reducir el costo de despacho.
- **Sincronía de Capacidades 100%:** Adición del bit de **SPI** y estandarización del bit de **Big Buffer** en todo el stack.
- **Observabilidad Refinada:** Logs hexadecimales estructurados `[DE AD BE EF]` con etiquetas direccionales inequívocas `[MCU -> SERIAL]` y `[SERIAL -> MCU]`.
- **Race Condition Protection:** Handshake robusto que maneja respuestas asíncronas de alta velocidad en emuladores.

### Novedades (enero 2026)

- **Cryptographic Self-Tests (KAT):** El sistema ahora realiza pruebas de respuesta conocida (Known Answer Tests) para SHA256 y HMAC-SHA256 al iniciar. Si las pruebas fallan, el sistema aborta el arranque (**Fail-Secure**).
- **Derivación de Claves HKDF (RFC 5869):** El handshake serie ya no usa el secreto compartido directamente; utiliza HKDF-SHA256 para derivar claves de autenticación efímeras, mejorando el aislamiento de claves.
- **Validación defensiva (C++):** Unificación de constructores delegados y validación de rangos GPIO para ayudar a prevenir accesos fuera de límites.
- **Compatibilidad Python 3.13:** Soporte completo para Python 3.13.9-r2 y uso de `asyncio.TaskGroup` para una gestión de tareas más robusta.

### Novedades (OpenWrt 25.12)

- **Detección de Hardware (Capabilities Discovery):** El protocolo incluye introspección (`rpc.pb.SystemService/GetCapabilities`) para conocer las características físicas del MCU (pines, arquitectura, features como EEPROM, DAC, FPU, I2C).
- **Integración con APK:** Paquetización moderna utilizando el sistema de paquetes **APK** de OpenWrt 25.12.7
- **Transporte de Alto Rendimiento:** Uso de `python3-pyserial` para un stack serie y de red nativo con control directo de modem pins y transporte tipado.
- **10/10 Eficiencia (uvloop):** Activación de `uvloop` (implementación de alto rendimiento basada en `libuv`) como bucle de eventos, ofreciendo un throughput 2-4x superior en operaciones seriales e IPC intensivas.
- **Logging Hexadecimal:** Todo el tráfico binario se registra mediante volcados hexadecimales en syslog.
- **Manejo explícito de errores:** Refactorización para reducir capturas genéricas.

---

### Detalles Técnicos del Stack Pigweed & Arquitectura de Clientes (ADR-0003)

- **Cloud Gateway en C++ Pigweed:** La comunicación del daemon y el Gateway utiliza Pigweed RPC sobre HDLC en un canal seguro con TLS mutuo (mTLS 1.3) y autenticación SPIFFE URI SAN.
- **Northbound GatewayControl y EdgeControl:** El Cloud Gateway C++ (`mcubridge-gateway-cpp`) expone los servicios Pigweed `GatewayControl` (Health, Dispatch) para clientes externos y `DeviceTelemetry` / `EdgeControl` para dispositivos de borde. Toda llamada incluye explícitamente el dispositivo de destino vía `target_device_id`.
- **Local IPC Nativo en OpenWrt:** En el Linux MPU de borde, los procesos del sistema, interfaces CGI y LuCI Web UI interactúan mediante llamadas nativas UBUS (`ubus call mcubridge ...`), eliminando sockets UNIX locales desprotegidos y reduciendo el consumo de RAM.
- **Datastore sin ida y vuelta al MCU:** Las consultas de datos locales se resuelven de forma inmediata en Linux usando la caché en memoria sincronizada por el daemon.
- **Telemetría consolidada:** `RuntimeState` registra métricas de drop/truncamiento por canal (`console_dropped_chunks`, `mailbox_truncated_messages`, etc.) y las expone en `/tmp/mcubridge_status.json`.
- **Persistencia vs Flash-wear:** Las colas de desbordamiento temporales apuntan a `/tmp` (`cloud_spool_dir=/tmp/mcubridge/spool`), mientras que el almacenamiento de archivos es persistente por defecto (`file_system_root=/srv/mcubridge/files`, en el overlay; se conserva en `sysupgrade`) o puede apuntar a una tarjeta SD montada en `/mnt`. La cuota por defecto es de 2 MiB para limitar el desgaste de la flash del router.
- **Autodiagnóstico del Spool:** Si el spool en disco sufre de problemas de espacio o corrupción, el daemon degrada su estado a *best effort* de forma automática, registrando el incidente en la telemetría sin bloquear el sistema.
- **Falla en Seguro con TLS:** Si `cloud_tls=1` y el archivo `cloud_cafile` no existe en la ruta configurada, el daemon abortará el arranque inmediatamente.
- **Arquitectura "Pure Telemetry Push" & Fleet Metrics:** El daemon de borde opera sin servidor HTTP local (eliminando puertos de escucha abiertos y superficie de ataque en el MPU). Toda la telemetría y métricas se transmiten en tiempo real vía Pigweed RPC (`DeviceTelemetry.ReportTelemetry`) hacia el Gateway central (`mcubridge-gateway-cpp`), que expone la observabilidad de la flota mediante `pw.metric.proto.MetricService` y `GatewayControl.GetTelemetry`.

## Guía rápida de UCI
```sh
uci set mcubridge.general.cloud_host='127.0.0.1'
uci set mcubridge.general.cloud_port='8443'
uci set mcubridge.general.cloud_tls='1'
# Opcional: cafile (si está vacío se usa el trust store del sistema)
uci set mcubridge.general.cloud_cafile='/etc/ssl/certs/bridge-ca.pem'
# Opcional (mTLS): solo si tu gateway exige certificados de cliente
uci set mcubridge.general.cloud_certfile='/etc/mcubridge/client.crt'
uci set mcubridge.general.cloud_keyfile='/etc/mcubridge/client.key'
uci set mcubridge.general.allowed_commands='ls cat uptime'
uci set mcubridge.general.serial_retry_timeout='0.75'
uci set mcubridge.general.serial_retry_attempts='3'
uci set mcubridge.general.serial_response_timeout='3.0'
uci set mcubridge.general.serial_handshake_min_interval='0.0'
uci set mcubridge.general.serial_handshake_fatal_failures='3'
uci commit mcubridge
```
- Usa `allowed_commands='*'` solo en entornos controlados; cualquier otro valor es sensible a mayúsculas/minúsculas (ruta exacta `/ruta/...` o patrón glob por nombre de ejecutable).
- Las rutas de certificados deben existir; de lo contrario, el daemon abortará el arranque.

## Plan de compatibilidad y toolchain

| Capa | Estado actual | Próximo paso controlado | Cómo se valida |
| --- | --- | --- | --- |
| Python (daemon en el MPU) | Base en Python 3.13+ (última versión del sistema). | Mantener compatibilidad con futuras versiones. | `bazel test //mcubridge:mcubridge_unit_tests` / `pytest` |
| Toolchain OpenWrt | SDK 25.12.7 (APK). | Compilación de paquetes APK. | `./1_compile.sh` |
| MCU Firmware | C++20 / Pigweed; almacenamiento acotado y diseño orientado a seguridad. | Compilación y cobertura según la configuración elegida. | `bazel run //tools:coverage_arduino_bin` |

- Para personalizar el SDK durante la compilación basta pasar la versión/target como argumentos:
	```sh
	./1_compile.sh 23.05.5 ath79/generic
	```
- Cuando se ejecute una rama candidata, usa el siguiente comando para asegurar que los tests pasan:
	```sh
	pytest --maxfail=1 --durations=10
	```

### Automatización operativa

- **Rotación de secretos:** Ejecuta la pestaña *Credentials & TLS* en LuCI para invocar `/usr/bin/mcubridge-rotate-credentials`. Esto regenera `mcubridge.general.serial_shared_secret`, reinicia el daemon y expone el snippet `#define BRIDGE_SERIAL_SHARED_SECRET "..."`.
- **Smoke test de hardware:** Ejecuta `/usr/bin/mcubridge-hw-smoke` para validar el enlace local, el estado FSM y la sincronización de reloj vía UBUS.
- **Harness multi-dispositivo:** Ejecuta `python3 tools/emulation/hardware_harness.py run` para verificar los ejemplos en hardware. Si ejecutas `led13_test.py` o `all_features_test.py`, pasa `--led-builtin-pin` con el `LED_BUILTIN` del core de la placa objetivo; el harness no asume el pin 13.
- **Consola Pigweed en Linux:** Para inspeccionar tráfico `pw_hdlc` / `pw_rpc` y logs tokenizados del enlace serie, detén `mcubridge` y ejecuta `python3 tools/console/pw_bridge_console.py --device /dev/ttyATH0`.

## Despliegue seguro

### 0. Credenciales compartidas (daemon, CGI y scripts)

> **Nota:** El sistema no debe desplegarse con secretos placeholder. En primer boot, el instalador provisiona un `serial_shared_secret` único si falta. Rota el material desde LuCI y pega el snippet `#define BRIDGE_SERIAL_SHARED_SECRET "..."` en tu sketch.

```sh
SECRET=$(openssl rand -hex 32)
uci batch <<EOF
set mcubridge.general.serial_shared_secret='$SECRET'
commit mcubridge
EOF
/etc/init.d/mcubridge restart
```

### 1. Autenticación del enlace serie MCU ↔ Linux

- El handshake usa un tag HMAC-SHA256 (16 bytes) derivado de `serial_shared_secret`; si el secreto no existe o es débil, el daemon se niega a arrancar.
- Genera un secreto único por dispositivo (mínimo 8 bytes, idealmente 32) y aplícalo antes de iniciar el servicio.

### 2. Políticas de comando y acceso sensible

- `allowed_commands` controla los binarios que el daemon puede lanzar. Un valor vacío significa *ningún comando permitido*.
- Cada acción sensible se puede permitir/denegar de forma granular con (`TopicAuthorization` en `tools/protocol/config_schema.proto`):
	- `cloud_allow_file_read` (MPU-local), `cloud_allow_file_write`, `cloud_allow_file_remove`
	- `cloud_allow_datastore_get`, `cloud_allow_datastore_put`
	- `cloud_allow_mailbox_read`, `cloud_allow_mailbox_write`
	- `cloud_allow_shell_run_async`, `cloud_allow_shell_poll`, `cloud_allow_shell_kill`
	- `cloud_allow_console_input`
	- `cloud_allow_digital_read`, `cloud_allow_digital_write`, `cloud_allow_digital_mode`
	- `cloud_allow_analog_read`, `cloud_allow_analog_write`, `cloud_allow_gpio_subscribe`
	- `cloud_allow_system_version`, `cloud_allow_system_free_memory`, `cloud_allow_system_bootloader`
	- `cloud_allow_spi_begin`, `cloud_allow_spi_end`, `cloud_allow_spi_transfer`, `cloud_allow_spi_config`
	- `cloud_allow_clock_sync`
- Configúralos en LuCI (sección **Services → McuBridge → Security**) o vía CLI:
	```sh
	uci set mcubridge.general.cloud_allow_file_write='0'
	uci set mcubridge.general.cloud_allow_mailbox_write='0'
	uci commit mcubridge && /etc/init.d/mcubridge reload
	```
- TopicAuthorization ahora opera en modo "deny-by-default": cualquier combinación no autorizada explícitamente se rechaza.

## Documentación Técnica y Normativa

- [Notas de diseño de seguridad funcional](safety/SIL2_SAFETY_MANUAL.md): Arquitectura de almacenamiento estático, POST y monitorización del máximo observado de `Bridge.process()`; no es una certificación ni una prueba formal de WCET.
- [Perfil de implementación criptográfica](security/FIPS140_3_SECURITY_POLICY.md): Algoritmos, KATs y límites de la zeroización; no es una política FIPS validada.
- [Especificación del Protocolo Binario](PROTOCOL.md): Framing Google Pigweed `pw_hdlc` (CRC-32 FCS), despacho `pw_rpc` (`PW_SERVICES`), Nanopb y servicios canónicos.

## Verificación y control de calidad

- **Tipado estático:** Ejecuta `pyright` en la raíz del repositorio.
- **Guardia del protocolo:** Corre `bazel run //:sync_generated_protocol` para asegurar consistencia del contrato binario.
- **Cobertura Python & C++:** Lanza `python tools/ci/coverage_python.py` y `python tools/ci/coverage_arduino.py` para obtener reportes de cobertura consolidados.
- **Métricas:** Consulta `/tmp/mcubridge_status.json` localmente en el dispositivo o vía `GatewayControl.GetTelemetry` / `pw.metric.proto.MetricService` en el servidor central `mcubridge-gateway-cpp`.
