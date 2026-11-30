# Plan de migración a Pigweed: ejecución consolidada

- **Estado:** PR #100–#105 y el empaquetado del Gateway C++ están integrados. La capa cliente Python usa `pw_rpc.Client` y el transporte UART envía mensajes Protobuf tipados mediante encoders Pigweed. La limpieza independiente del servidor está cerrada; sigue pendiente el corte coordinado del dispatcher Linux para requests MCU → Linux mediante `pw::rpc::Server`. La resiliencia de `pw_transfer` (cancelación repetida, drenaje de workers, shutdown y harness físico Mega) está en PR #169, abierta y no integrada. En el último run consultado (`46331023372`, SHA `4c0783bf2115ef676b17f5c818c8624811cec2ff`), Tox lint falló únicamente porque Black solicita reformatear `tools/hardware/test_mega_physical_e2e.py`; cppcheck, typecheck, agent-parity, codebase-auditor, luci y el lockfile pasaron; el job Gateway seguía en ejecución. La validación en Mega físico y la pérdida real de alimentación continúan pendientes.
- **Base:** ADR-0002 — `docs/architecture/decisions/0002-pigweed-hdlc-rpc-migration.md` y ADR-0003 — `docs/architecture/decisions/0003-pigweed-gateway-cpp-replacement.md`.
- **Protocolo canónico:** `tools/protocol/mcu_wire.proto`, `tools/protocol/config_schema.proto` y `tools/protocol/cloud_gateway.proto`.
- **Integración MCU:** submódulo `third_party/avr_pigweed_port`, exportado como biblioteca Arduino `PigweedAVR`.
- **Alcance de hardware:** AVR Mega 2560, SAMD21 y ESP32-S3. No ampliar esta migración a Arduino Yún ni a su plataforma OpenWrt específica.

Este documento sustituye la hoja de ruta histórica de cinco fases, que describía como pendientes tareas ya integradas (HDLC, servicios Protobuf/Pigweed y servidor RPC del firmware). El estado se debe actualizar con evidencia de código, pruebas y CI, no por la mera existencia de archivos generados.

## Objetivo y reglas de ejecución

Completar la migración de la comunicación MCU-MPU a las APIs nativas de Pigweed y reducir al mínimo el código manual de transporte, serialización, despacho, correlación y streaming.

Reglas obligatorias:

1. **Una sola fuente de verdad:** los contratos y servicios viven en los `.proto`; los bindings y metadatos se generan. No mantener tablas paralelas manuales de servicios, métodos, tipos o dispatch.
2. **Usar Pigweed directamente:** preferir `pw_rpc.Client`, `pw_rpc.Server`, `pw_hdlc`, `pw_tokenizer`, Nanopb y los descriptores oficiales frente a codificadores, decodificadores, correladores o wrappers duplicados.
3. **No añadir abstracciones sin necesidad:** un adaptador solo se justifica para integrar límites reales (asyncio, pyserial, AEAD, UBUS o HAL), no para volver a implementar una API Pigweed.
4. **Compatibilidad de recursos:** AVR ATmega2560 con buffers y almacenamiento estáticos, Zero-STL y sin asignación dinámica. Medir Flash, SRAM y stack en vez de asumir que una abstracción es gratuita.
5. **Preservar comportamiento de borde, no APIs legacy:** mantener las firmas y respuestas UBUS/LuCI que sigan siendo necesarias en el MPU. `LocalBridge`/`CloudBridge` gRPC no son contratos a preservar: ADR-0003 ordena migrarlos a Pigweed y eliminarlos en el corte único del Gateway.
6. **Preservar seguridad:** mantener AEAD, HKDF/HMAC, autenticación del handshake, anti-replay, límites de payload y errores explícitos.
7. **Conservar el runtime del MPU:** asyncio permanece como runtime del daemon edge para HAL/UBUS/procd. El Gateway central es un servicio Linux C++ independiente; no se conserva el Gateway Python ni se introduce un sidecar.
8. **Cambios de protocolo coordinados:** no reservar campos Protobuf eliminados; actualizar el contrato y todos sus consumidores conjuntamente. No prometer compatibilidad de firmware mixto si el wire format no la ofrece.
9. **Validación por etapa:** pruebas unitarias, de contrato, emulación y CI antes de avanzar a la etapa siguiente. No fusionar una etapa con CI fallida.

## Cierre del alcance independiente de `pw::rpc::Server`

La revisión de código posterior al commit `285d984` no identifica otra sustitución productiva independiente que deba ejecutarse antes de integrar el servidor nativo. Los elementos restantes pertenecen al servidor MCU → Linux o a límites que deben conservarse:

- `SerialTransport.send_raw()`: retirado de la API productiva; los mocks residuales se eliminaron en `285d984`.
- `tools/emulation/protocol_fuzzer.py::_send_raw()`: se conserva. Es el escritor de bytes del fuzz harness y no es el antiguo método de transporte `SerialTransport.send_raw()`.
- `send_rpc_message()`: se conserva como salida tipada del transporte y usa los encoders oficiales `pw_rpc.packets`; no implementa un dispatcher ni un servidor RPC.
- `send_mcu_status()`: se conserva como fachada de aplicación que completa respuestas con el `call_id` recibido y delega la codificación al transporte Pigweed.
- `_active_client_route_keys`: se conserva únicamente para clasificar dirección de paquetes y evitar que el tráfico MCU no asociado a una llamada cliente sea consumido por `pw_rpc.Client`. No duplica la correlación ni el ciclo de vida que ya administra el cliente.
- `LOCAL_RPC_HANDLERS`: no se elimina aisladamente porque también resuelve routing local de operaciones invocadas desde cloud; su retiro requiere migrar conjuntamente ambas rutas al servidor Pigweed.
- `_process_rpc_packet()`, `mcu_registry` y `BridgeService.handle_mcu_frame()`: son el dispatcher de entrada MCU → Linux. Su eliminación depende directamente del servidor upstream y no debe simularse mediante una tabla alternativa.

Por tanto, el alcance independiente del servidor está cerrado por auditoría. No se introduce una segunda tabla, un wrapper de RPC ni un proceso sidecar. El siguiente cambio funcional debe ser un corte coordinado del endpoint serial: servidor Pigweed nativo, integración de handlers, empaquetado y pruebas de contrato en una misma entrega.

## Estado consolidado del ecosistema

| Subsistema | Estado comprobado | Pendiente |
|---|---|---|
| HDLC y canales lógicos | Firmware y daemon usan HDLC; Python conserva el adaptador pyserial, AEAD, `FrameDecoder` y el demultiplexado de canal RPC/log/consola | El demultiplexado de paquetes RPC sigue en Python hasta integrar `pw::rpc::Server` en el proceso serial |
| RPC MCU | El firmware MCU registra servicios Pigweed y usa `pw::rpc::Server`/`Client`; el MPU usa `pw_rpc.Client` para llamadas originadas en Linux | Falta un `pw::rpc::Server` upstream dentro del daemon UART para requests MCU → Linux; no confundirlo con el servidor TLS de `mcubridge-gateway-cpp` |
| Esquema Protobuf | `tools/protocol/mcu_wire.proto` y `config_schema.proto` 100% migrados a RPC Pigweed nativo; `enum Command`, `CMD_*`, `cmd_opts` eliminados | Ninguno |
| Descriptores Python | `PW_SERVICES` se construye desde descriptores Pigweed y `BY_COMMAND_ID` fue eliminado | `OperationSpec` sigue alimentando `build_mcu_dispatch`; el mapa manual `LOCAL_RPC_HANDLERS` aún conecta métodos a handlers Python |
| Cliente RPC Python | `serial.py` invoca unary/streaming con `pw_rpc.Client`; `_active_server_call_ids` y `_active_rpc_packet_ids` fueron eliminadas. `pw_rpc.Client` posee la correlación y finalización de llamadas; `_active_client_route_keys` sólo distingue la dirección de los paquetes REQUEST/response para no consumir los status MCU no asociados a una llamada cliente | El daemon todavía decodifica `RpcPacket` para separar respuestas cliente de requests servidor y enrutar eventos de estado MCU |
| GPIO streaming | Firmware expone `SubscribePins` con `NanopbServerWriter` y el daemon consume el stream nativo vía `pw_rpc.Client` con backpressure | Ninguno |
| HAL periférico MCU | GPIO, entradas ADC y SPI sustituidos por `pw_digital_io` (`DigitalIn`/`DigitalOut`/`DigitalInOut`), `pw_analog::AnalogInput` y `pw_spi::Initiator`; los backends Arduino están en `avr_pigweed_port` y se compilan en host/emulador y archivos 32-bit | Validación eléctrica en Mega 2560, SAMD21 y ESP32-S3. `analogWrite()` permanece como PWM Arduino porque `pw_analog` solo define entrada ADC y no hay API PWM upstream equivalente |
| Timers MCU | `etl::callback_timer` sustituido en `BridgeClass` por tres `pw::chrono::SystemTimer` upstream: cambio de baudrate, entrada al bootloader y timeout de handshake. El Port usa un registro intrusivo de capacidad fija y `PollSystemTimers()` en el loop cooperativo; los callbacks no corren en ISR ni requieren threads | AVR Port PR #29 y PR #31 integradas; PR #31 mergeada en `3d783389807c13271a46c29c5b9505d5d20ca9db` y CI 1BITS/4BITS aprobada. PR #160 valida la integración Bridge, el comportamiento de reprogramación/cancelación y las mediciones del firmware Mega. `awaitSynchronization()` y los `delay()` de reset en `ArchTraits.h` quedan fuera de esta sustitución |
| API de aplicación | El código invoca operaciones tipadas por nombre canónico Pigweed; `LocalBridge` y `CloudBridge` gRPC fueron retirados | La entrada MCU → Linux todavía ejecuta `LOCAL_RPC_HANDLERS`, `mcu_registry` y `BridgeService.handle_mcu_frame()`; aún no es despacho por servidor Pigweed |
| Generador | Generador `generate.py` limpio de catálogos y tablas de comandos obsoletas | Ninguno |
| Transferencia de archivos | `pw_transfer` upstream integrado en AVR Mega 2560, SAMD21, ESP32-S3, daemon y Gateway; transferencias EEPROM y `FileSystem.upload()` cubiertas por Fleet Mesh. PR #169 añade regresiones para cancelación repetida de lectura/escritura, worker que falla tras cancelar, drenaje durante `SerialTransport.stop()`, serialización de operaciones y contadores. Incluye harness físico opt-in `tools/hardware/test_mega_physical_e2e.py` para compilar/flashear Mega, LinkSync autenticado, RPC, `pw_log`, EEPROM de 4.080 bytes, reconexión, upload y métricas. | Falta cerrar CI de PR #169 (Black pendiente en el runner físico), ejecutar harness en placa real y probar pérdida real de alimentación/recuperación EEPROM. La cancelación del worker bloqueante se completa por drenaje antes de liberar el lock; no se promete abort instantáneo. |
| Estructura C++ | 0 supresiones `NOLINT`, sin shims legacy, llamadas directas a APIs de Nanopb y Pigweed | Ninguno |
| Contenedores | `pw::Vector<T, N>` de capacidad fija para buffers de aplicación; su almacenamiento es inline y no requiere heap. La exportación Arduino del header se prueba desde un consumer probe separado | PR #29 CI exitoso: pruebas de tipos no triviales, copia/movimiento, `erase()`, iteradores y exportación Arduino pasaron. El firmware completo Mega 2560 ya tiene medición de Flash/SRAM y stack simavr en CI; margen de stack medido: 798 B. La prueba física queda separada. |
| Logs y tokenizer | `pw_log` tokenizado activo en AVR Mega 2560, SAMD21 y ESP32-S3; backend AVR entrega por HDLC canal LOG y el daemon usa `pw_tokenizer.Detokenizer`. La base Mega 2560 está empaquetada; el daemon acepta una base CSV individual o un directorio Pigweed con varios `*.pw_tokenizer.csv`, respetando precedencia explícita, sistema y fallback del paquete. CI conserva ahora los CSV de Renode/SAMD21 y QEMU/ESP32-S3 como artefactos. | Todavía falta promover los CSV de SAMD21 y ESP32-S3 al paquete versionado y comprobar la unión multiarch contra los tres ELFs. |
| Métricas Pigweed | MCU registra `pw::metric::MetricService` con métricas estáticas de frames, estado seguro, WCET, memoria y stack; `pw_transfer::TransferService` usa los callbacks upstream `StartCallback`/`EndCallback` para medir inicios, finalizaciones, fallos, abortos y duración de transferencias servidoras. Gateway C++ expone su propio `MetricService` con contadores globales de sesiones, dispatches, reportes de telemetría y rechazos. PR #162 incorpora el servicio upstream al catálogo daemon, lectura periódica MCU→daemon y muestras tipadas. El daemon contabiliza operaciones `pw_transfer`: lecturas/escrituras, bytes, fallos, abortos por cancelación y duración acumulada; también publica tramas `pw_log` recibidas y fallos de detokenización en `DaemonMetrics`. Las muestras MCU se limitan a 32, con rutas de 96 bytes y textos de 64 bytes para respetar Nanopb. | CI de PR #162 pendiente; faltan métricas MCU de chunks/retries (la API pública upstream de `TransferService` sólo ofrece callbacks de inicio/fin), validación en runtime de contadores y validación del RPC `GetTelemetry` sobre TLS/Pigweed con ACL real. Gateway ya conserva snapshots acotados por dispositivo (128 dispositivos, 2048 bytes por blob, TTL 10 min) y los expone sólo con regla ACL específica. |
| Port AVR Pigweed | `pw_rpc` y `pw_transfer` upstream; el dispatcher `pw_rpc_avr` fue retirado. `pw_transfer` conserva solo la adaptación cooperativa requerida por bare-metal Arduino. El staging cooperativo de `pw_transfer`/`pw_log` y de los backends `pw_spi`/`pw_digital_io`/`pw_analog` está consolidado en `tools/ci/arduino_toolchains.sh` y compartido por los scripts de host, lint, emulador y archivos 32-bit. | Validación física UART/HDLC en hardware real. |
| Gateway C++ (`mcubridge-gateway-cpp`) | Servicio Linux C++20 standalone con `pw::rpc::Server`, `pw::transfer::TransferService`, mTLS 1.3 SPIFFE, ACL deny-by-default y empaquetado de producción (`GNUInstallDirs` `cmake --install`, `Dockerfile` multi-stage endurecido + `Dockerfile.dockerignore`, unidad `systemd` sandboxed + `env.example`, y verificación de empaquetado en CI). Fuera de OpenWrt APK por diseño (colector upstream, no paquete de router). | Validación en despliegue físico de flota. |
| CI y validación | Matriz automatizada cubre Tox, cobertura Python/Arduino/Gateway, `arduino-examples`, `simavr`, `Renode`, `QEMU Xtensa`, `Fleet Mesh`, fuzzing y verificación de `cmake --install` / unidad `systemd` / contrato CLI del Gateway. | Validación física UART/HDLC pendiente de hardware real. |

## Actualización de estado — 29 de noviembre de 2026

- **`pw_transfer`:** la integración funcional MCU/daemon/Gateway y las transferencias de archivos siguen siendo la base implementada. PR #168 trabaja sobre el ciclo de vida de cancelación cloud y de sesión: el worker bloqueante se protege frente a la cancelación de la coroutine, se espera su terminación antes de liberar el lock o resetear el Manager, y el Gateway reconcilia el estado del transfer al terminar el hilo.
- **Recuperación EEPROM:** una escritura interrumpida puede dejar la EEPROM parcialmente modificada. La recuperación documentada y probada por software vuelve a stagear la imagen completa y comienza un nuevo `EepromService.Write` en offset 0; la recuperación sólo se considera completa tras una lectura integral idéntica byte por byte. La prueba de emulación termina el daemon durante una transferencia y verifica reconexión y reescritura completa.
- **Estado de validación:** los cambios anteriores están en PR #168, rama `fix/pw-transfer-cloud-cancellation-lifecycle`, y no forman parte de `main` mientras el PR permanezca abierto. En el SHA consultado `584d77ea5c082771e84cb953e87d45f8ab69b19a`, CodeQL, typecheck, cppcheck y los análisis CodeQL finalizaron correctamente; Tox lint falló por formato Black en `tools/emulation/test_fleet_mesh_hardware_e2e.py`; el job del Gateway y el APK OpenWrt seguían ejecutándose. No declarar el bloque cerrado hasta corregir lint y obtener el resultado final de la CI principal. OpenWrt APK no es gate de aceptación prioritario.
- **Límites de evidencia:** las pruebas de daemon y emuladores no equivalen a una prueba de pérdida de alimentación sobre EEPROM física ni a una validación UART/HDLC en hardware real. Ambas siguen pendientes como validaciones de hardware.

## Estado del corte coordinado y residuos erradicados (ADR-0003 en PR #85)

El corte coordinado ordenado por ADR-0003 se ejecutó en PR #85 (`feat/multi-arch-pigweed-clean-compilers`), eliminando todos los contratos, stubs y dependencias obsoletas:

- **Gateway Python eliminado:** `mcubridge-gateway/gateway.py`, sus tests asociados, y sus scripts de ejecución fueron completamente removidos del repositorio.
- **Dependencias gRPC/HTTP2 purgadas:** `grpclib`, `h2`, `hpack` e `hyperframe` fueron retiradas de `pyproject.toml`, `requirements/runtime.toml`, `1_compile.sh`, `.github/actions/setup-python-tox/` y sus paquetes OpenWrt (`feeds/python3-grpclib/`, `feeds/python3-h2/`, `feeds/python3-hpack/`, `feeds/python3-hyperframe/`) fueron eliminados.
- **Harness y mocks obsoletos retirados:** `tools/testing/mock_stream.py` y `mcubridge/tests/test_mock_stream_harness.py` eliminados.
- **Contratos legacy gRPC extirpados:** `CloudBridge`, `LocalBridge`, `FileRead`, `FileWrite` y `FileRemove` fueron completamente removidos de `cloud_gateway.proto`. El protocolo canónico northbound ahora expone `GatewayControl`, `EdgeControl` y `DeviceTelemetry` sobre Pigweed RPC.
- **Clientes northbound migrados:** `mcubridge-client-examples` y `mcubridge_client` operan 100% sobre `GatewayClient` con `pw_rpc.Client`, canales HDLC framing y TLS 1.3 mTLS.
- **Gateway Pigweed C++ activo:** `mcubridge-gateway-cpp` es el único gateway soportado; implementa mTLS 1.3 con SPIFFE ID (`spiffe://mcubridge/device/...`, `spiffe://mcubridge/client/...`), segregación de sesiones concurrentes por principal, enrutamiento determinista de telemetría y comandos hacia el daemon edge.
- **Implementación completada en C++ Gateway (Etapa 7):** El servicio `pw_transfer::TransferService` está registrado en `mcubridge-gateway-cpp/src/gateway_main.cc` con `BufferTransferHandler` (recursos 1 y 0x4D454741) y `BoundedFileTransferHandler` (recurso 2) con confinamiento estricto de rutas, cuotas acotadas y escrituras atómicas transaccionales a disco.

## Orden de ejecución

| Orden | Etapa | Trabajo y criterio de salida | Estado |
|---:|---|---|---|
| 0 | Estabilización de CI | Matriz de CI verde en `main`; PR #67 integrado | **Completada** |
| 1 | Inventario y ADR | Contrastar implementación con ADR-0002; identificar rutas Pigweed reales y restos legacy. Este documento consolida el orden actualizado | **Completada** |
| 2 | Cliente RPC Python y salida tipada | El lado cliente usa `pw_rpc.Client`; `send_raw()` y `send_status()` fueron sustituidos por `send_rpc_message()`. La API admite mensajes Protobuf validados por descriptor y un `call_id` explícito para responses/statuses; el encoder genérico fue retirado del módulo generado. | **Cliente y salida tipada completados; servidor MCU → Linux pendiente** |
| 3 | Streaming GPIO | Consumir `GpioService.SubscribePins` como server-streaming Pigweed; eliminar polling/confirmación y demultiplexación manual solo cuando el ciclo de vida del stream esté cubierto. Probar cancelación, cierre, reconexión y backpressure | **Completada** |
| 4 | API de aplicación | Cambiar los servicios Python y clientes para invocar métodos RPC por contrato/descriptores, sin `CMD_*`; mantener UBUS y contratos externos sin capas de compatibilidad innecesarias | **Completada** |
| 5 | Generador | Derivar tipos, cardinalidad, service/method IDs, handlers y validaciones desde descriptors Protobuf/Pigweed; retirar catálogos duplicados y tablas `commands` | **Completada** |
| 6 | Firmware | Consolidar los servicios MCU generados y `pw::rpc::Server` y `pw::rpc::Client`; retirar adaptadores de paquetes y despacho manual de comandos legacy. Mantener HAL, AEAD y restricciones AVR | **Completada** |
| 7 | Transferencias | Adoptar upstream `pw_transfer` como único protocolo de contenido de archivos; implementar backends Linux/MCU y migrar clientes en ambos sentidos | **Implementada y validada en CI** — #100 y #101 mergeados; Fleet Mesh valida EEPROM y upload MCU → Linux. Pendiente prueba física UART/HDLC |
| 8 | Estructura C++ | Eliminación total de capas de compatibilidad o shims legacy; 0 supresiones `NOLINT` en todo el código C++ de producción y tests | **Completada** |
| 9 | Contenedores y buffers | `pw::Vector<T, N>` para buffers mutables de capacidad fija, almacenamiento inline y sin heap; `pw::span` para vistas no propietarias. El Bridge usa `pw::Vector` para el secreto compartido, pines de seguridad y suscripciones | **Implementada; Port AVR validado en CI y exportación Arduino comprobada. Medición integrada de SRAM/Flash del firmware Mega pendiente en PR #160** |
| 10 | Validación integral | CI del HEAD final de #101: matriz principal aprobada, incluidos Mega, Gateway C++, simavr, Renode, QEMU Xtensa, Fleet Mesh, fuzzing y cobertura. OpenWrt APK no es criterio de aceptación del usuario para esta etapa | **Validación automatizada completada; hardware físico pendiente** |
| 11 | Unificación Canónica de Tópicos y Manejadores | Contratos unificados al espacio canónico `rpc.pb.<Service>/<Method>`. Erradicación completa de `grpclib`, `CloudBridge`, `LocalBridge`, feeds y mocks asociados. Gateway C++ Pigweed (`mcubridge-gateway-cpp`) con `GatewayControl`, `EdgeControl`, `DeviceTelemetry` y mTLS 1.3 SPIFFE validado | **Completada** |

## Detalle de la etapa 2: cliente RPC Python (PR #68)

Implementación consolidada en `mcubridge/mcubridge/transport/serial.py`:

- Usa `pw_hdlc.decode.FrameDecoder` y decodifica `RpcPacket` con `pw_rpc.packets`.
- Sustituyó `PendingCommand`, la asignación manual de `call_id` y `correlate_frame` por `pw_rpc.Client.from_modules(callback_client.Impl(), ...)` alimentado por los descriptores oficiales de `PW_SERVICES`.
- Enruta la cardinalidad del método (`Method.Type.UNARY` vs `Method.Type.SERVER_STREAMING`) directamente desde `pw_rpc.descriptors.Method`.
- Propaga explícitamente el `call_id` entrante hasta las respuestas a peticiones MCU → Linux (`DataStore.get`, `Mailbox.*`, `Process.*`); se eliminaron `_active_server_call_ids` y `_active_rpc_packet_ids`. `_active_client_route_keys` conserva únicamente la dirección request/response; `pw_rpc.Client` sigue gestionando la correlación y finalización de llamadas cliente. Los errores MCU no asociados a llamadas cliente siguen el camino de estado.
- `send_rpc_message()` genera requests, responses, server-stream packets y statuses con los encoders oficiales de Pigweed (`encode_request`, `encode_response`, `encode_server_stream`, `encode_server_error`); rechaza métodos no registrados en requests, tipos incorrectos y payloads raw no vacíos. No queda un encoder RPC genérico en el módulo generado ni en `SerialTransport`.

Criterios de aceptación:

1. Los métodos unary se invocan mediante el cliente oficial Pigweed y sus descriptores.
2. Las respuestas OK y streams de llamadas iniciadas por Linux se entregan a `pw_rpc.Client`, que administra sus call IDs; los errores MCU no-OK / `SERVER_ERROR` se preservan para el handler de estado del daemon.
3. `process_packet` recibe los paquetes RPC entrantes después de validar HDLC y descifrar AEAD cuando corresponda.
4. El canal de salida Pigweed entrega bytes al writer serial sin bloquear el event loop y conserva el orden requerido por el transporte.
5. Handshake, LinkReset, cambio de baudrate y consola siguen funcionando, con excepciones explícitas si necesitan un flujo de control previo o fuera de RPC.
6. Las pruebas demuestran equivalencia funcional y no dependen de mocks que reimplementen internamente Pigweed.
7. El código manual retirado y el código nuevo se cuantifican; no se acepta una capa adicional que aumente la complejidad sin reemplazar lógica.

## Detalle de la etapa 3: streaming GPIO (`SERVER_STREAMING`)

El firmware (`mcubridge-library-arduino/src/Bridge.cpp`) expone `GpioService::SubscribePins` mediante `pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>` y `pw_transfer` gestiona contenido binario. El handler EEPROM del ATmega2560 expone el recurso fijo `0x4D454741`; E5 (#100) completa su acceso cloud. E6 (#101) completa la ruta MCU → Linux mediante el recurso `FILE_UPLOAD_RESOURCE_ID`. Los handlers Linux/Gateway mantienen los límites de almacenamiento, cuotas, autorización y staging.

Cambios en el daemon y el contrato:

1. `SerialTransport` invoca `rpc.pb.GpioService/SubscribePins` como método `SERVER_STREAMING` a través de `pw_rpc.Client`, registrando callbacks `on_next`, `on_completed` y `on_error`.
2. Los paquetes `PacketType.SERVER_STREAM`, `PacketType.RESPONSE` y `PacketType.SERVER_ERROR` asociados al `call_id` activo se entregan a `rpc_client.process_packet`; `PinUpdateEvent` se encola en una cola acotada (`_stream_event_queue`) con política de backpressure antes de despachar a `GpioService.handle_pin_update_event`.
3. Se eliminan `CMD_PIN_SUBSCRIBE_RESP`, `CMD_PIN_UPDATE_EVENT`, `BY_SERVER_STREAM`, `GpioService.on_subscribe_resp`, `PendingCommand` y `SerialTransport.correlate_frame`.
4. `GpioService` cancela explícitamente el stream (`cancel_pin_stream`) al deshabilitar la última suscripción activa y restaura las suscripciones activas (`resubscribe_pins`) tras reconectar y sincronizar el enlace serie.

## Detalle de las etapas 4 y 5: API de aplicación, servicios y generador sin comandos legacy

1. **Eliminación integral de `CMD_*` y tablas redundantes:**
   - Se removió completamente `enum Command` y la opción `rpc_command` de `tools/protocol/mcu_wire.proto` y `tools/protocol/config_schema.proto`.
   - Se eliminó `BY_COMMAND_ID` y `command_id` en `OperationSpec`. Toda la resolución de métodos en Python y C++ se realiza de forma directa mediante descriptores canónicos de Pigweed (`PW_SERVICES`) y Nanopb.
   - En `tools/protocol/generate.py` y sus plantillas Jinja2 (`protocol.py.j2`, `protocol_client.py.j2`, `rpc_protocol.h.j2`), se eliminaron las tablas de comandos estáticas y la lógica de catálogo paralela.
   - Los servicios de aplicación (`BridgeService`, `ClockSyncService`, `GpioService`, `RuntimeService`, `UbusService`, `FileSystemService`, etc.) y sus clientes invocan métodos nativos de `pw_rpc` por nombre de servicio y método Protobuf.
   - Se mantienen las interfaces UBUS/LuCI propias del MPU. El contrato gRPC `LocalBridge` no se preserva: sus consumidores deben migrarse a Pigweed antes de eliminarlo en el corte único de ADR-0003.



**Límite de la implementación RPC Linux (pendiente de sustitución nativa):** el paquete upstream `pw_rpc` para Python implementa un `Client`, no un `Server`; los paquetes dirigidos al servidor no se pueden procesar con `Client.process_packet()`. Por eso, las llamadas MCU → Linux todavía se decodifican en `_process_rpc_packet()` y se despachan mediante `BridgeService.handle_mcu_frame()`, `LOCAL_RPC_HANDLERS` y `mcu_registry`. `send_rpc_message()` usa encoders Pigweed, pero no equivale a `pw::rpc::Server`. La pequeña tabla `_active_client_route_keys` sólo clasifica la dirección del paquete; no gestiona el estado ni la finalización de las llamadas, que siguen a cargo de `pw_rpc.Client`. La integración correcta consiste en alojar el servidor C++ upstream dentro del proceso del daemon (o una biblioteca nativa en el mismo proceso), dejar que Python conserve la propiedad de UART/HDLC/AEAD, y conectar los responders C++ con el event loop asyncio sin bloquear `ChannelOutput::Send()`. Los handlers raw unary de Pigweed permiten conservar un `RawUnaryResponder` para finalizar la respuesta después de completar la coroutine Python. Deben resolverse las cardinalidades y direcciones reales de todos los métodos, incluidos los casos de streaming, antes de generar los servicios nativos. El servidor de `mcubridge-gateway-cpp` no es sustituto: atiende sesiones northbound TLS, no el enlace serie MCU ↔ Linux. No declarar completa esta migración hasta validar build y empaquetado MIPS/OpenWrt, integración UART/AEAD, respuestas, errores, streams, reconexión y hardware.

## Detalle de las etapas 6 y 7: Firmware y streaming de archivos (Opción 1)

1. **Firmware C++ Nanopb y Pigweed RPC:**
   - Se eliminó el dispatch manual de comandos numéricos y sus estructuras intermedias en `Bridge.cpp`.
   - Registro y ciclo de vida de servicios mediante `pw::rpc::Server` y `pw::rpc::Client`.
   - Paridad multi-arquitectura de `pw_log` + `pw_tokenizer`: el backend tokenizado (`PW_TOKENIZE_TO_BUFFER` -> `pw_log_avr_SetLogSink` -> `HDLC_ADDRESS_LOG`) está activo en AVR ATmega2560, SAMD21 MKR WiFi 1010, ESP32-S3 Nano ESP32 y compilaciones host, reemplazando `pw_log_null` y permitiendo detokenización end-to-end en `SerialTransport`.
2. **Transferencias de archivos (upstream `pw_transfer`):**
   - `pw_transfer` es el único protocolo de transferencia de archivos; el RPC legacy `FileSystemService.Read`, el RPC unario transicional `FileSystemService.Write` (ADR-0008 / E9), los hooks HAL SD sin uso (`writeFile`, `readFileChunk`) y las intercepciones unarias en `runtime.py` (antiguo desvío `mcu/eeprom`) se eliminaron en favor de streaming nativo `pw_transfer`. `Bridge.transferClient()` se conserva explícitamente junto a `Bridge.transferService()`.
   - El servicio upstream `pw.transfer.Transfer` y su `Thread<1, 1>` cooperativo están integrados en las tres arquitecturas soportadas (AVR ATmega2560, SAMD21 MKR WiFi 1010 y ESP32-S3 Nano ESP32), y Fleet Mesh verifica `FileSystem.upload()` en los 3 nodos simultáneamente.
   - En el Gateway C++ standalone (`mcubridge-gateway-cpp`), tanto `GatewayClientSession` como `GatewaySession` registran `pw::transfer::TransferService` con `BufferTransferHandler` y `BoundedFileTransferHandler` (`staging.bin` en recurso 2). `GatewayControlService::Dispatch` coordina la sincronización de archivos de staging entre el cliente autenticado y el dispositivo edge de destino.
   - En el daemon MPU (`mcubridge`), el servicio de control registra `rpc.pb.FileTransferService` (`PushToLinux` y `FetchFromLinux`), interactuando como cliente `pw_transfer` con el Gateway mediante `PwTransferManager`, aplicando validación de seguridad de rutas `_get_safe_path` y cuotas de almacenamiento `write_with_quota`.
   - En `mcubridge-client-examples`, `GatewayClient` incorpora `push_file_to_device` y `fetch_file_from_device` de alto nivel, completando el canal de transferencia end-to-end hacia el filesystem local de OpenWrt.
   - `fileio_test.py` valida transferencias streaming bidireccionales concurrentes.

## Detalle de las etapas 8 y 9: Estructura C++, cero supresiones NOLINT y gestión estática de memoria

1. **Calidad de código C++ y cero NOLINT:**
   - Cero supresiones `NOLINT` en todo el código C++ de producción y pruebas (`mcubridge-library-arduino/`).
   - Todos los checks de `clang-tidy` (bugprone, cert, clang-analyzer, cppcoreguidelines, misc, modernize, performance, readability) pasan con 0 advertencias.
   - `cppcheck` pasa con 0 errores y 0 advertencias sobre los 11 archivos C++ del proyecto.
2. **Contenedores y buffers estáticos:**
   - Buffers acotados fijos para HDLC, RPC y AEAD.
   - Cero asignación dinámica de memoria (`malloc`/`new`) en rutas críticas del MCU.
   - Uso exclusivo y unificado de `pw::span` para vistas de memoria contiguas seguras.

## Detalle de la etapa 10: Validación integral y métricas finales

1. **Evidencia de pruebas y análisis estático:**
   - **Pruebas y cobertura C++ (`tools/ci/coverage_arduino.sh`, baseline histórico; no atribuir estos porcentajes al HEAD actual sin el artefacto correspondiente):**
     - Líneas: 99.8%
     - Funciones: 100.0%
     - Ramas: 97.8% (supera el umbral mandatorio $\ge 95\%$)
     - Clang-Tidy: 0 advertencias, 0 supresiones `NOLINT`.
     - Cppcheck: 0 advertencias, 0 errores.
   - **Pruebas y cobertura Python (`tools/ci/coverage_python.py`, baseline histórico; no atribuir estos porcentajes al HEAD actual sin el artefacto correspondiente):**
     - 899 pruebas unitarias y de integración superadas (899 passed, 0 failed en 134s).
     - Cobertura total de líneas: 97.81% (supera $\ge 95\%$).
     - Cobertura pura de ramas: 96.86% (1017/1050, supera $\ge 95\%$).
   - **Herramientas de auditoría y tipado:**
     - Pyright: 0 errores, 0 advertencias.
     - Pyrefly: 0 diagnósticos.
     - Vulture: 0 código muerto detectado (código de salida 0).
     - Flake8: 0 problemas.
     - Black: 100% formateado según PEP 8.
     - `codebase_auditor.py` (Semgrep + AST): 0 violaciones detectadas.

## Detalle de la etapa 11: unificación canónica de tópicos, manejadores y erradicación de residuos

1. **Unificación de `Topic.*` con servicios Pigweed:**
   - Erradicación de los códigos cortos legacy (`"a"`, `"d"`, `"sh"`, `"file"`, etc.) en `config_schema.proto` y plantillas generadoras.
   - Alineación 1:1 de `Topic` con los nombres canónicos de servicios Pigweed (`GpioService`, `DataStoreService`, `FileSystemService`, `MailboxService`, `ProcessService`, `SpiService`, `SystemService`, `ClockSyncService`, `ConsoleWrite`).
   - Eliminación total de clases de acción huérfanas (`CommonAction`, `DigitalAction`, `DatastoreAction`, etc.) y de la opción `rpc.pb.actions` en Protobuf.

2. **Unificación determinista de `cloud_topic` y eliminación de `mcu_handler`:**
   - Erradicación de strings ad-hoc dispersos en Protobuf (`system/version/value`, `system/bridge/handshake/value`, `console/out`, `mailbox/incoming`, `spi/transfer/resp`, etc.).
   - Derivación canónica universal de tópicos según la regla 3-segmentos:
     - Peticiones RPC: `{prefix}/req/{Service}/{Method}`
     - Respuestas RPC: `{prefix}/res/{Service}/{Method}`
     - Eventos y telemetría: `{prefix}/evt/{Service}/{Method|Message}`
   - Eliminación total de la opción legacy `mcu_handler` en Protobuf y unificación del despacho canónico sobre `rpc.pb.<Service>/<Method>` y `(service_id, method_id)` en `BridgeService`.

3. **Migración northbound al Gateway Pigweed (ADR-0003):**
   - El corte coordinado se completó: `mcubridge-gateway` Python, `grpclib`, `GatewayLocalBridgeService`, `LocalBridge` y `CloudBridge` fueron totalmente erradicados.
   - El Gateway Pigweed C++ (`mcubridge-gateway-cpp`) gestiona las sesiones concurrentes, expone `GatewayControl`, `EdgeControl` y `DeviceTelemetry`, y maneja mTLS 1.3 con derivación estricta de identidad desde SPIFFE ID del certificado X.509, evitando cualquier suplantación de `x-device-id`.
   - Clientes de ejemplo y tests northbound interactúan mediante `GatewayClient` sobre Pigweed RPC.

4. **Saneamiento de pruebas y documentación:**
   - Actualización de todos los casos de prueba de integración, métricas, telemetría y propiedades de tópicos a las rutas canónicas.
   - Sincronización estricta de `docs/PROTOCOL.md`, `mcubridge-gateway/README.md` y `mcubridge-client-examples/README.md`.

## Medición y reporte por etapa

Cada cambio de implementación debe reportar:

- Archivos y rutas legacy eliminadas o reducidas.
- APIs Pigweed usadas directamente y justificación de cada adaptador restante.
- Número de líneas manuales antes/después, separando producción, tests y código generado.
- Resultados de tests y CI por arquitectura.
- Flash y SRAM estática mediante `resource_report.json`; stack máximo solo cuando exista una medición runtime de la arquitectura. Los reportes y el método están documentados en `docs/architecture/pigweed_resource_measurements.md`.
- Riesgos de despliegue y si se requiere actualizar firmware y daemon juntos.

No contabilizar código generado como reducción de código manual ni comparar líneas sin separar tests y scaffolding. No eliminar código únicamente por su nombre: verificar todos los productores, consumidores y rutas de seguridad antes de retirarlo.


## Actualización de estado — 30 de noviembre de 2026 (PR #169)

- **`pw_transfer` y ciclo de vida:** PR #169 agrega pruebas de regresión para cancelaciones repetidas de `transfer_read` y `transfer_write`, preservación del lock mientras el worker bloqueante termina, serialización de la siguiente operación, propagación de `OSError` desde el worker y drenaje del worker al ejecutar `SerialTransport.stop()`. Estas pruebas cubren la liberación ordenada de recursos en el daemon; no demuestran todavía comportamiento en hardware físico.
- **Logs/tokenizer:** se refuerza la prueba de recepción de un frame HDLC autenticado de `pw_log`, incluyendo contadores de frames recibidos y fallos de detokenización. Se añaden/ajustan los targets de bases tokenizer para Mega, SAMD21 y ESP32-S3. La promoción y validación integral multi-arquitectura de los CSV versionados continúa como pendiente independiente.
- **Harness físico Mega:** el runner `tools/hardware/test_mega_physical_e2e.py` y el entorno `tox -e mega-hardware` permiten compilar y cargar `MeshFullServices`, comprobar LinkSync autenticado, RPC, marcador `pw_log`, round-trip EEPROM, reconexión del daemon, `FileSystem.upload()` y métricas Gateway. Requiere autorización explícita `--allow-eeprom-overwrite` porque sobrescribe los 4.080 bytes del recurso EEPROM de aplicación. Comando: `tox -e mega-hardware -- --port /dev/ttyACM0 --allow-eeprom-overwrite`. El harness está implementado, pero no ejecutado todavía en la placa del usuario; la interrupción real de alimentación sigue siendo manual.
- **CI observado:** run `46331023372` para SHA `4c0783bf2115ef676b17f5c818c8624811cec2ff`: `cppcheck`, `typecheck`, `agent-parity`, `codebase-auditor`, `luci` y preparación del lockfile pasaron. `Tox (lint)` falló porque Black solicita reformatear `tools/hardware/test_mega_physical_e2e.py`. `Standalone Pigweed Linux Gateway` seguía `in_progress` al consultar; varios jobs de emulación/host fueron omitidos por dependencias. No declarar CI verde ni PR #169 terminada hasta corregir Black y obtener el resultado completo del CI principal.
- **Pendientes globales que no se cierran con PR #169:** migrar el dispatcher entrante MCU → Linux a `pw::rpc::Server` nativo y retirar `LOCAL_RPC_HANDLERS`/`mcu_registry`/`BridgeService.handle_mcu_frame()` en un corte coordinado; completar la publicación/validación multiarch de tokenizer CSV; validar métricas y `GetTelemetry` con TLS/ACL reales y cubrir lo que la API upstream no expone (chunks/retries sin instrumentación manual duplicada); validar periféricos en las tres placas; ejecutar pruebas físicas UART/HDLC y de recuperación ante pérdida de alimentación; completar el objetivo independiente de AVR 100% Bazel puro y cerrar los pendientes de limpieza Bazel/documentación que sigan presentes en HEAD. La PR #169 es cobertura de resiliencia, no el cierre global de la migración.


## Corrección de CI — 30 de noviembre de 2026

- **Fallo reproducido:** en el run `46331023372`, el job `Tox (lint)` falló exclusivamente en `black --check --diff .`: el archivo `tools/hardware/test_mega_physical_e2e.py` requería envolver en varias líneas la excepción de protección EEPROM y la opción Typer `--allow-eeprom-overwrite`. Ruff y clang-tidy dentro del mismo entorno finalizaron correctamente.
- **Corrección aplicada:** commit `19aa4677a5c59f032dc7b7f92cc9021dc8113141` reformatea esos dos bloques en la misma rama de PR #169. La corrección aún necesita un nuevo resultado de CI; no se marca lint como aprobado hasta que el job vuelva a ejecutarse sobre este HEAD.
- **Gateway:** el job del run anterior terminó cancelado antes de ejecutar los tests nativos y el build/packaging, por lo que no constituye evidencia de éxito ni de fallo funcional. Debe validarse en el nuevo run.

- **Reejecución de CI:** el run `46331740610` quedó `cancelled` durante la actualización secuencial del documento de pendientes; no produjo jobs verificables. La API de GitHub rechazó reintentar ese run cancelado. Se requiere un nuevo run sobre el HEAD consolidado actual para validar la corrección de Black y el Gateway; el estado sigue abierto.

- **Nuevo fallo de lint en HEAD `362a6f2430abc7c4cd270bcfa4e350d0220d163d`:** el run `46332123729` confirmó que Black pasa (186 archivos), pero Ruff falla por la línea 113 del harness físico Mega (123/120 caracteres). Commit `f46436ba862e1242db84a2948d26144a49a20339` divide el literal en dos cadenas adyacentes; queda pendiente confirmar Ruff en un run sobre el nuevo HEAD. En ese run, typecheck, agent-parity, luci, codebase-auditor, cppcheck y lockfile pasaron; Gateway seguía ejecutándose y los jobs de host/fuzzing/ejemplos fueron omitidos, por lo que no hay validación integral todavía.
