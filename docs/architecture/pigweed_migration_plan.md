# Plan de migración a Pigweed: ejecución consolidada

- **Estado:** PR #169 (`test: close Pigweed lifecycle and telemetry regression gaps`) está mergeado en `main`; su CI terminó en verde. Quedaron integradas las regresiones de cancelación repetida de `pw_transfer`, drenaje de workers, retención de locks, cierre de `SerialTransport`, métricas de `pw_log` y el harness opt-in de aceptación física Arduino Mega 2560. El harness está implementado, pero todavía no se ha ejecutado sobre la placa física. La pérdida real de alimentación y la recuperación tras power-cycle físico siguen siendo gates de validación de hardware, no tareas de implementación de PR #169.
- **Base:** ADR-0002 — `docs/architecture/decisions/0002-pigweed-hdlc-rpc-migration.md` y ADR-0003 — `docs/architecture/decisions/0003-pigweed-gateway-cpp-replacement.md`.
- **Protocolo canónico:** `tools/protocol/mcu_wire.proto`, `tools/protocol/config_schema.proto` y `tools/protocol/cloud_gateway.proto`.
- **Integración MCU:** submódulo `third_party/avr_pigweed_port`, exportado como biblioteca Arduino `PigweedAVR`.
- **Alcance de firmware validado:** AVR Mega 2560 y ESP32-S3. SAMD21 conserva únicamente un probe de APIs Pigweed ARMv6-M; no se declara firmware Bridge soportado hasta completar build/link y validación. No ampliar esta migración a Arduino Yún ni a su plataforma OpenWrt específica.

Este documento sustituye la hoja de ruta histórica de cinco fases, que describía como pendientes tareas ya integradas (HDLC, servicios Protobuf/Pigweed y servidor RPC del firmware). El estado se debe actualizar con evidencia de código, pruebas y CI, no por la mera existencia de archivos generados.

## Objetivo y reglas de ejecución

Completar la migración de la comunicación MCU-MPU a las APIs nativas de Pigweed y reducir al mínimo el código manual de transporte, serialización, despacho, correlación y streaming.

Reglas obligatorias:

1. **Una sola fuente de verdad:** los contratos y servicios viven en los `.proto`; los bindings y metadatos se generan. No mantener tablas paralelas manuales de servicios, métodos, tipos o dispatch.
2. **Usar Pigweed directamente:** preferir `pw_rpc.Client`, `pw_rpc.Server`, `pw_hdlc`, `pw_tokenizer`, Nanopb y los descriptores oficiales frente a codificadores, decodificadores, correladores o wrappers duplicados.
3. **No añadir abstracciones sin necesidad:** un adaptador solo se justifica para integrar límites reales (asyncio, pyserial, AEAD, UBUS o HAL), no para volver a implementar una API Pigweed.
4. **Compatibilidad de recursos:** AVR ATmega2560 con almacenamiento acotado donde lo requiera el presupuesto de memoria, STL consolidada con la implementación AVR libstdc++ fijada y sin asignación dinámica en rutas que exigen comportamiento estático. Medir Flash, SRAM y stack en vez de asumir que una abstracción es gratuita.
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
| HAL periférico MCU | GPIO, ADC y SPI consumen las interfaces Pigweed y los targets Arduino API del AVR port; el HAL común no selecciona arquitectura. La selección de primitivas de watchdog, memoria, nonce y bootloader se realiza mediante fuentes de plataforma seleccionadas por Bazel. | Validación eléctrica pendiente en Mega 2560 y ESP32-S3. SAMD21 no tiene firmware Bridge soportado en este estado. `analogWrite()` permanece como PWM Arduino porque `pw_analog` solo define entrada ADC y no hay API PWM upstream equivalente. |
| Timers MCU | `pw::chrono::SystemTimer` upstream gestiona cambio de baudrate, entrada al bootloader y timeout de handshake mediante el loop cooperativo del AVR port. Las operaciones de reset y primitivas físicas de cada plataforma viven en fuentes seleccionadas por Bazel; `ArchTraits.h` fue retirado. | La validación física del rollover de `millis()` y del ciclo de timers sigue pendiente. |
| API de aplicación | El código invoca operaciones tipadas por nombre canónico Pigweed; `LocalBridge` y `CloudBridge` gRPC fueron retirados | La entrada MCU → Linux todavía ejecuta `LOCAL_RPC_HANDLERS`, `mcu_registry` y `BridgeService.handle_mcu_frame()`; aún no es despacho por servidor Pigweed |
| Generador | Generador `generate.py` limpio de catálogos y tablas de comandos obsoletas | Ninguno |
| Transferencia de archivos | `pw_transfer` upstream integrado y probado por CI en AVR Mega 2560 y ESP32-S3, daemon y Gateway. La ruta SAMD21 no se considera soportada mientras solo exista el probe ARMv6-M. PR #169 incorpora regresiones de cancelación, drenaje de workers y serialización; existe harness físico opt-in para Mega. El recurso EEPROM de aplicación fue retirado por ADR-0009. | Ejecutar el harness físico Mega para UART/HDLC, RPC, `pw_log` y upload MCU→Linux. La cancelación del worker bloqueante se completa por drenaje antes de liberar el lock; no se promete abort instantáneo. |
| Estructura C++ | 0 supresiones `NOLINT`, sin shims legacy, llamadas directas a APIs de Nanopb y Pigweed | Ninguno |
| Contenedores | `pw::Vector<T, N>` de capacidad fija para buffers de aplicación; su almacenamiento es inline y no requiere heap. La exportación Arduino del header se prueba desde un consumer probe separado | PR #29 CI exitoso: pruebas de tipos no triviales, copia/movimiento, `erase()`, iteradores y exportación Arduino pasaron. El firmware completo Mega 2560 ya tiene medición de Flash/SRAM y stack simavr en CI; margen de stack medido: 798 B. La prueba física queda separada. |
| Logs y tokenizer | `pw_log` tokenizado y `pw_tokenizer` se validan en AVR Mega 2560 y ESP32-S3; la base Mega está empaquetada y el daemon acepta CSV individual o directorio multiarch. SAMD21 no tiene firmware Bridge enlazado en este estado. | Falta promover/validar las bases CSV de las arquitecturas con firmware soportado y comprobar cada base contra su ELF. |
| Métricas Pigweed | MCU registra `pw::metric::MetricService` con métricas estáticas de frames, estado seguro, WCET, memoria y stack; `pw_transfer::TransferService` usa los callbacks upstream `StartCallback`/`EndCallback` para medir inicios, finalizaciones, fallos, abortos y duración de transferencias servidoras. Gateway C++ expone su propio `MetricService`. PR #162 está mergeado: daemon registra el servicio upstream, recoge muestras MCU fuera del loop serial y publica muestras tipadas; contabiliza operaciones `pw_transfer` y frames/fallos de detokenización `pw_log`. Gateway conserva snapshots acotados por dispositivo (128 dispositivos, 2048 bytes por blob, TTL 10 min) y `GetTelemetry` exige ACL específica. | No hay callback público upstream para métricas MCU de chunks/retries; no inventar contadores. Falta validar la cadena de telemetría en despliegue físico con permisos/ACL reales y observar contadores con tráfico real. |
| Port AVR Pigweed | `pw_rpc` y `pw_transfer` upstream; el dispatcher `pw_rpc_avr` fue retirado. `pw_transfer` conserva solo la adaptación cooperativa requerida por bare-metal Arduino. El staging cooperativo de `pw_transfer`/`pw_log` y de los backends `pw_spi`/`pw_digital_io`/`pw_analog` está consolidado en `tools/ci/arduino_toolchains.sh` y compartido por los scripts de host, lint, emulador y archivos 32-bit. | Validación física UART/HDLC en hardware real. |
| Gateway C++ (`mcubridge-gateway-cpp`) | Servicio Linux C++20 standalone con `pw::rpc::Server`, `pw::transfer::TransferService`, mTLS 1.3, ACL deny-by-default y build/paquetización Bazel (`gateway_dist_tar`, OCI image y tests de packaging). PR #177 sustituye OpenSSL por wolfSSL 5.9.4 y elimina los linkopts OpenSSL. | El build Gateway detectó configuración RSA SP inválida (`WOLFSSL_SP_MATH` sin `WOLFSSL_HAVE_SP_RSA`); PR #177 elimina `WOLFSSL_SP_MATH` para usar RSA genérico. Falta CI verde y validar TLS 1.3, mTLS, X.509, SPIFFE URI-SAN y empaquetado. Fuera de OpenWrt APK por diseño. |
| CI y validación | Matriz automatizada cubre Tox, cobertura Python/Arduino/Gateway, firmware Bazel AVR y ESP32-S3, probes SAMD21, ejemplos Arduino independientes, emulación, Fleet Mesh, fuzzing y empaquetado Bazel del Gateway. | Validación física UART/HDLC, periféricos y boot-epoch nonce freshness pendientes en hardware real. |

## Integración de backends Pigweed en Bridge — 29 de noviembre de 2026

- **`pw_chrono`:** `BridgeClass` mantiene tres `pw::chrono::SystemTimer` upstream (baudrate, bootloader y handshake), ejecutados cooperativamente desde `process()`. El backend AVR usa registro intrusivo de capacidad fija; no crea workers ni ejecuta callbacks desde ISR.
- **`pw_digital_io`:** `hal.cpp` usa `ArduinoDigitalIn` y `ArduinoDigitalOut` para estados seguros y `Bridge.cpp` usa las clases upstream para configurar/observar pines. El modo de observación usa `ArduinoDigitalInOut(..., configure_pin=false)` para no alterar dirección, pull-up ni latch.
- **`pw_assert`:** el firmware incluye la fachada upstream y el backend AVR; el hook fatal fuerza el estado seguro antes de detenerse y evita emitir texto crudo por UART/HDLC. El PR #35 incorporó el ajuste de backend para no enviar cadenas de diagnóstico en el target Arduino.
- **`pw_log`:** `BridgeClass` enruta logs tokenizados por el backend AVR al canal HDLC LOG; el backend actualizado toma snapshots atómicos del sink/nivel y ejecuta el sink fuera de la sección crítica.
- **Fijación del Port:** AVR PR #59 está integrado en `main` mediante `01122df108e87141b76e6d8ad53d74c56e7dd3aa`. Bridge PR #177 valida además el export de Arduino SPI que se está proponiendo en Port PR #60; por ahora, el gitlink y el `git_override` apuntan juntos al mismo HEAD inmutable `5b7d1831308ff571014537deaf15d69866225793`. Después del merge de #60, ambos deben moverse juntos a su merge commit.
- **Validación:** el backend AVR de `pw_chrono`, `pw_digital_io`, `pw_assert` y `pw_log` tiene CI host/AVR aprobada, incluidos los dos CRC variants de PR #35/#36. Aún no se declara validación eléctrica de GPIO ni validación física de timers, interrupciones, `INT_MIN` en el backend real y sink/reentrancia en Arduino Mega 2560.

## Lista vigente de pendientes Pigweed — 30 de noviembre de 2026

Los estados separan implementación, integración en Bridge y validación en hardware. Un módulo con backend implementado no se considera validado físicamente.

| Prioridad | Área | Estado | Pendiente concreto |
|---|---|---|---|
| P0 | Integración AVR port → Bridge | AVR Port #59 ya está mergeado; Bridge #177 valida el siguiente export SPI de Port PR #60 con `MODULE.bazel` y gitlink sincronizados al mismo commit. | Completar CI del HEAD de #177; después del merge de #60 sincronizar ambos pins al merge commit y ejecutar validación física Mega 2560. |
| P0 | `pw_rpc` MCU → Linux | Parcial; el cliente Python upstream está integrado, pero el daemon aún despacha requests MCU mediante `_process_rpc_packet()`, `mcu_registry`, `LOCAL_RPC_HANDLERS` y `BridgeService.handle_mcu_frame()`. | Implementar servidor upstream `pw::rpc::Server` en el proceso del daemon (biblioteca nativa C++ integrada, sin sidecar), conectar responders con asyncio y migrar handlers unary/streaming. Mantener Python como propietario de UART/HDLC/AEAD. Validar empaquetado MIPS/OpenWrt y contrato end-to-end. |
| P1 | `pw_chrono` | Implementado en Bridge y AVR port: `SystemClock` y tres `SystemTimer` cooperativos; PR #35 CI verde. | Validar en Mega físico rollover de `millis()`, rearmado/cancelación, orden de callbacks, límites de latencia y ausencia de ejecución desde ISR. Revisar por separado hooks de avance de reloj de test para que no introduzcan controles de fault/test en producción. |
| P1 | `pw_digital_io` | Implementado con interfaces upstream y backend AVR; PR #35 CI verde. | Validar eléctricamente en Mega 2560 entrada, salida, pull-up, latch inicial y modo observation-only sin alterar configuración. Repetir matriz en SAMD21 y ESP32-S3 cuando haya hardware disponible. |
| P1 | `pw_assert` | Backend AVR integrado; PR #35 y #36 mergeadas y CI CRC32_1BITS/4BITS verde. Incluye salida segura y corrección de formato `INT_MIN`. | Ejecutar pruebas controladas de assert/check en hardware y verificar estado seguro, ausencia de texto crudo por UART/HDLC y comportamiento de reset/fatal. |
| P1 | `pw_log` / `pw_tokenizer` | Backend tokenizado HDLC integrado; PR #35/#36 CI verde. Tests cubren snapshot atómico y reemplazo reentrante del sink. | Validar en Mega logs concurrentes/desde ISR según contrato, reemplazo del sink y pérdida/overflow de buffers. Consolidar CSV multiarch SAMD21/ESP32-S3 en paquete versionado y verificar cada base contra su ELF. |
| P1 | `pw_transfer` | Integrado MCU/daemon/Gateway; PR #163/#169 mergeadas. Cancelación segura drena worker, retiene lock y evita reutilizar sesión vieja. El recurso EEPROM de aplicación se elimina en PR #177/ADR-0009; el upload MCU→Linux permanece. | Ejecutar harness en Mega físico para UART/HDLC y upload. No prometer abort inmediato: el Manager Python no expone API pública de abort por operación. |
| P1 | `pw_metric` | MCU, daemon y Gateway integrados; PR #162 mergeada, con `GetTelemetry` y ACL específica. | Verificar en despliegue físico muestras reales MCU→daemon→Gateway y autorización ACL. No añadir métricas MCU de chunks/retries sin API pública upstream que las exponga. |
| P2 | ETL → Pigweed | PR #177 elimina ETL del código productivo, ejemplos, tests, build metadata y entorno CI; `BridgeFsm` sustituye la FSM anterior y los callbacks usan `pw::InlineFunction`. | Gate de cierre: CI debe aprobar el check de ausencia de ETL y el test del sincronizador de dependencias. Las menciones históricas en documentación no son dependencias. |
| P2 | Bridge firmware 100% Bazel | El AVR port ya es Bazel puro y Bridge produce firmware de producción AVR Mega 2560 y ESP32-S3 mediante Bazel. Arduino CLI se conserva para ejemplos independientes y todavía existen scripts de staging/toolchain para esos consumidores. | Migrar los consumidores restantes de staging manual y emulación a artefactos Bazel; retirar scripts solo cuando sus consumidores estén cubiertos. No hay CMake en el árbol del port ni en el build Gateway. |
| P2 | `pw_crypto` | Parcial; proveedores actuales incluyen Mbed TLS/PSA y wolfCrypt según target. | Auditar APIs upstream Pigweed realmente disponibles y las primitivas AEAD/HKDF necesarias. No introducir wrappers que solo renombren proveedores ni sustituir criptografía funcional sin equivalencia y mediciones. |
| P2 | Validación multi-arquitectura | CI construye firmware Bazel AVR Mega 2560 y ESP32-S3; SAMD21 solo compila el probe portable ARMv6-M. | Mantener pruebas de build/tokenizer para firmware soportado; decidir si se financia y completa el firmware SAMD21. Completar validación eléctrica/temporal en hardware real. |
| P3 | Gateway / despliegue | Gateway C++ Pigweed y empaquetado CI integrados. | Validar despliegue físico de flota, TLS/mTLS, identidad SPIFFE, ACL y telemetría en entorno real. OpenWrt APK no bloquea el objetivo actual salvo que se vuelva a incluir expresamente en el alcance. |

### Criterios de cierre de los cuatro backends solicitados

- `pw_chrono`: código y CI completados; hardware Mega pendiente.
- `pw_digital_io`: código y CI completados; validación eléctrica pendiente.
- `pw_assert`: código y CI completados, incluida regresión `INT_MIN`; validación de fatal/assert en placa pendiente.
- `pw_log`: código y CI completados, incluida reentrancia del sink; validación física y cierre de distribución tokenizer multiarch pendientes.

## Actualización de estado — 29 de noviembre de 2026

- **PR #169 — mergeado:** CI principal verde. Las pruebas de regresión de `pw_transfer` cubren cancelación repetida en lecturas/escrituras, worker que falla después de cancelar al caller, retención del lock hasta finalizar el worker, drenaje de operaciones durante `SerialTransport.stop()`, serialización del uso del Manager y contabilización de métricas sin duplicados.
- **`pw_log`:** pruebas de recepción HDLC autenticada, detokenización, contadores de fallos y backend AVR (snapshot atómico/reemplazo reentrante del sink) están integradas. La validación física del sink y la distribución final de las bases tokenizer multiarch siguen siendo pendientes independientes.
- **Harness físico Mega:** `tools/hardware/test_mega_physical_e2e.py` y el target opt-in `tox -e mega-hardware` están integrados. El harness contempla compilación/flasheo, LinkSync autenticado por UART/HDLC, RPC, marcador `pw_log`, upload MCU→Linux y auditoría de métricas Gateway. El harness no se ejecuta en CI genérico.
- **Retiro de EEPROM de aplicación:** PR #177 elimina el handler de transferencia, staging Gateway, sincronización daemon, RPC cloud, métodos cliente y permisos LuCI. Solo permanece el boot epoch privado de ADR-0005.
- **Pendiente de validación física:** ejecutar el harness en un Arduino Mega real para verificar UART/HDLC, LinkSync, periféricos, `pw_log` y upload MCU→Linux. La validación del boot epoch sigue separada y no implica sobrescribir EEPROM de aplicación.
- **Alcance del cierre:** la implementación y las regresiones automatizadas de PR #169 están terminadas. Los dos puntos anteriores son validaciones de hardware pendientes; no deben presentarse como fallas del CI ni como trabajo de implementación aún abierto.

## Estado del corte coordinado y residuos erradicados (ADR-0003 en PR #85)

El corte coordinado ordenado por ADR-0003 se ejecutó en PR #85 (`feat/multi-arch-pigweed-clean-compilers`), eliminando todos los contratos, stubs y dependencias obsoletas:

- **Gateway Python eliminado:** `mcubridge-gateway/gateway.py`, sus tests asociados, y sus scripts de ejecución fueron completamente removidos del repositorio.
- **Dependencias gRPC/HTTP2 purgadas:** `grpclib`, `h2`, `hpack` e `hyperframe` fueron retiradas de `pyproject.toml`, `requirements/runtime.toml`, `1_compile.sh`, `.github/actions/setup-python-tox/` y sus paquetes OpenWrt (`feeds/python3-grpclib/`, `feeds/python3-h2/`, `feeds/python3-hpack/`, `feeds/python3-hyperframe/`) fueron eliminados.
- **Harness y mocks obsoletos retirados:** `tools/testing/mock_stream.py` y `mcubridge/tests/test_mock_stream_harness.py` eliminados.
- **Contratos legacy gRPC extirpados:** `CloudBridge`, `LocalBridge`, `FileRead`, `FileWrite` y `FileRemove` fueron completamente removidos de `cloud_gateway.proto`. El protocolo canónico northbound ahora expone `GatewayControl`, `EdgeControl` y `DeviceTelemetry` sobre Pigweed RPC.
- **Clientes northbound migrados:** `mcubridge-client-examples` y `mcubridge_client` operan 100% sobre `GatewayClient` con `pw_rpc.Client`, canales HDLC framing y TLS 1.3 mTLS.
- **Gateway Pigweed C++ activo:** `mcubridge-gateway-cpp` es el único gateway soportado; implementa mTLS 1.3 con SPIFFE ID (`spiffe://mcubridge/device/...`, `spiffe://mcubridge/client/...`), segregación de sesiones concurrentes por principal, enrutamiento determinista de telemetría y comandos hacia el daemon edge.
- **Implementación completada en C++ Gateway (Etapa 7):** El servicio `pw_transfer::TransferService` está registrado en `mcubridge-gateway-cpp/src/gateway_main.cc` con `BufferTransferHandler` (recurso 1) y `BoundedFileTransferHandler` (recurso 2) con confinamiento estricto de rutas, cuotas acotadas y escrituras atómicas transaccionales a disco. El recurso EEPROM 0x4D454741 fue retirado por ADR-0009.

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
| 7 | Transferencias | Adoptar upstream `pw_transfer` como único protocolo de contenido de archivos; implementar backends Linux/MCU y migrar clientes en ambos sentidos | **Implementada y validada en CI** — #100 y #101 mergeados; Fleet Mesh valida staging de archivos y upload MCU → Linux. El recurso EEPROM de aplicación fue retirado por ADR-0009. Pendiente prueba física UART/HDLC |
| 8 | Estructura C++ | Eliminación total de capas de compatibilidad o shims legacy; 0 supresiones `NOLINT` en todo el código C++ de producción y tests | **Completada** |
| 9 | Contenedores y buffers | `pw::Vector<T, N>` para buffers mutables de capacidad fija, almacenamiento inline y sin heap; `pw::span` para vistas no propietarias. El Bridge usa `pw::Vector` para el secreto compartido, pines de seguridad y suscripciones | **Implementada; Port AVR validado en CI y exportación Arduino comprobada. Medición integrada de SRAM/Flash del firmware Mega incorporada en PR #160; la validación física sigue separada** |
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

El firmware (`mcubridge-library-arduino/src/Bridge.cpp`) expone `GpioService::SubscribePins` mediante `pw::rpc::NanopbServerWriter<rpc_pb_PinUpdateEvent>` y `pw_transfer` gestiona contenido binario. El antiguo handler EEPROM `0x4D454741` y su flujo E5 quedan retirados por ADR-0009. E6 (#101) mantiene la ruta MCU → Linux mediante `FILE_UPLOAD_RESOURCE_ID`. Los handlers Linux/Gateway mantienen los límites de almacenamiento, cuotas, autorización y staging.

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


## Actualización de estado — 29 de noviembre de 2026 (PR #169 mergeado)

- **`pw_transfer` y ciclo de vida:** PR #169 está integrado. Las regresiones cubren cancelaciones repetidas de `transfer_read` y `transfer_write`, retención del lock hasta que finaliza el worker bloqueante, serialización de la siguiente operación, propagación de errores del worker y drenaje durante `SerialTransport.stop()`. Se verifica que los contadores no se incrementen dos veces.
- **Logs/tokenizer:** quedan integradas las pruebas de recepción de frames HDLC autenticados de `pw_log`, detokenización y contadores de fallos. Las bases tokenizer de Mega, SAMD21 y ESP32-S3 tienen cobertura de tests; la promoción/validación de los CSV versionados en el paquete multiarch sigue siendo un punto independiente.
- **Harness físico Mega:** `tools/hardware/test_mega_physical_e2e.py` y `tox -e mega-hardware` están integrados. El harness contempla LinkSync autenticado, RPC, marcador `pw_log`, `FileSystem.upload()` y métricas Gateway. Está implementado, no ejecutado todavía en placa física.
- **CI:** el CI del HEAD final de PR #169 terminó en verde y el PR fue mergeado. Los runs fallidos/cancelados de commits intermedios ya no describen el estado actual y se conservan únicamente en el historial de GitHub.
- **Seguridad EEPROM:** la EEPROM de aplicación no se modifica ni se expone por transferencia; el boot epoch privado de ADR-0005 sigue siendo necesario.
- **Pendientes globales ajenos al cierre de PR #169:** la sustitución del dispatcher entrante MCU → Linux por un servidor `pw_rpc` upstream dentro del proceso del daemon; validación de métricas/`GetTelemetry` con TLS y ACL reales; publicación multiarch de tokenizer CSV; validación eléctrica de periféricos; ejecución del harness en Mega físico y power-cycle real; y objetivo independiente de AVR 100% Bazel puro. PR #169 cierra su alcance de resiliencia, no la migración Pigweed completa.


## Migración Bazel del AVR Port — alcance separado (29 de noviembre de 2026)

La migración a Bazel puro del repositorio `isantolin/avr_pigweed_port` es un workstream de build independiente de la auditoría funcional de Pigweed descrita en este plan. No debe contarse como migración de una biblioteca Pigweed ni como prueba de que la integración MCU/daemon/Gateway está completa.

**Estado verificado en el submódulo fijado por Bridge:** `third_party/avr_pigweed_port` ya no contiene `CMakeLists.txt` ni archivos `.cmake`. El port posee targets Bazel para firmware ATmega2560, probes RPC/Transfer, test runner, SimAVR, exportación Arduino y reportes de memoria. Bzlmod resuelve dependencias fijadas y CI valida el grafo con un lockfile generado durante la ejecución. Ese lockfile es un artefacto temporal de Bazel: `MODULE.bazel.lock` se mantiene fuera del control de versiones y nunca forma parte de un commit o PR. La fuente de verdad versionada son `MODULE.bazel`, los overrides y las revisiones inmutables de las dependencias. CI no archiva ni publica el lockfile: se genera en el workspace efímero del job y desaparece al finalizar la ejecución. La deuda actual corresponde a consumidores y CI del Bridge, no al build system del port.

**Pendientes de integración Bridge, en orden:**

1. Mantener Bazel como único build de firmware de producción BridgeControl; retirar compilaciones Arduino CLI duplicadas.
2. Validar `bridge_firmware_nano_esp32` como binario enlazado real con SDK/toolchain del port.
3. Convertir `pw_transfer_compile` en un probe Bazel equivalente antes de retirar su compilación Arduino CLI.
4. Reducir el staging y compilado manual de Pigweed en `arduino_toolchains.sh` cuando los sketches restantes consuman el grafo Bazel/export Arduino.
5. Derivar clang-tidy de los flags/acciones Bazel, eliminando el grafo manual de includes.
6. Validar la selección de primitivas HAL por `select()` de Bazel; mantener las guardas Arduino CLI solo en los archivos de plataforma para los ejemplos heredados.
7. Conservar reportes ELF, tokenizer y `pw_bloat` derivados del mismo ELF Bazel.
8. Retirar scripts de staging/compilación manual solo cuando sus consumidores hayan migrado y los gates CI estén verdes; no queda CMake/Ninja en el AVR port.

**Criterio de cierre del port:** build y validación del port ejecutados exclusivamente con Bazel, incluyendo firmware, probes, test runner, SimAVR, exportación y reportes. **Criterio de cierre de Bridge:** firmware AVR y ESP32-S3 enlazados desde Bazel, reportes desde ELF Bazel, ningún build alternativo de firmware de producción y eliminación de compilaciones manuales de Pigweed cuando ya no sean necesarias para ejemplos independientes.

La lista técnica detallada y los criterios por etapa son autoritativos en `avr_pigweed_port/docs/architecture/pure_bazel_migration.md`. Esta sección mantiene el plan Pigweed de Bridge sincronizado sin mezclar la deuda Bazel con los porcentajes de utilización de bibliotecas Pigweed.


## Actualización de integración Pigweed — 30 de noviembre de 2026

- **AVR Port → Bridge:** PR #59 se integró en `main` con commit `01122df`. Bridge PR #177 consume temporalmente el HEAD de Port PR #60 (`5b7d183`) para validar el target SPI exportado; el gitlink y el pin Bzlmod permanecen idénticos y deben actualizarse juntos al merge commit de #60.
- **PR #171 — ETL delegates → Pigweed:** mergeado el 30 de noviembre de 2026 en `43dfc12108fb397eb33b90205e94adf1c3b857f5`. Su alcance fue únicamente sustituir cinco familias de callbacks `etl::delegate`; el inventario restante de aquella PR quedó supersedido por la retirada ETL de PR #177.
- **Límite histórico de PR #171:** la migración de callbacks no completaba por sí sola ETL. PR #177 amplió el cambio a los usos restantes y retiró la dependencia del build/CI. La validación final depende de CI del HEAD actual; la retirada de ETL no equivale a una auditoría completa de todo uso de la biblioteca estándar C++.
- **Inventario histórico ETL:** `etl::string_view`, `etl::array`, `etl::pair`, algoritmos, optional, index_sequence y `etl::fsm` eran los usos identificados al cerrar PR #171. PR #177 los retiró del código productivo; el check `check_avr_pigweed_upstream_only.sh` y el test del manifiesto/CI son los gates de regresión.
- **Validación física:** siguen pendientes las pruebas reales en Arduino Mega 2560 de `pw_chrono`, `pw_digital_io`, `pw_assert`, `pw_log`, `pw_transfer` y la cadena `pw_metric`; el harness físico está implementado pero no se ha ejecutado en placa. No convertir CI/emulación en evidencia de validación eléctrica o power-cycle.
- **Prioridad arquitectónica principal:** sustituir el dispatcher manual MCU → Linux por un `pw::rpc::Server` upstream dentro del proceso del daemon, sin sidecar ni segunda tabla de dispatch. Python conserva UART/HDLC/AEAD y asyncio como runtime.
- **Bazel puro AVR Port:** el árbol fijado por Bridge ya está basado en Bazel; el trabajo pendiente es cerrar la integración y eliminar caminos paralelos que aún existan en Bridge.

## Actualización ETL → Pigweed — PR #171 (29 de noviembre de 2026)

- **Implementación parcial en PR #171:** los cinco usos productivos de `etl::delegate` fueron sustituidos por `pw::InlineFunction`: `BridgeClass::StatusHandler`, callbacks de `ProcessClass`, callbacks de `MailboxClass`, callback de `DataStoreClass` y sink de salida AEAD chunked.
- **Memoria:** cada tipo usa almacenamiento inline acotado de `2 * sizeof(void*)`; no se habilita `PW_FUNCTION_ENABLE_DYNAMIC_ALLOCATION` ni se introduce un allocator. Los callbacks retenidos se transfieren mediante referencias rvalue y conversiones `static_cast<T&&>` del lenguaje C++, sin incluir `<utility>` ni depender de la STL; las invocaciones de callbacks de una sola operación los consumen y limpian el estado pendiente.
- **API pública:** los callbacks que se guardan deben pasarse como temporales `pw::InlineFunction` o moverse explícitamente desde una variable existente. Los ejemplos y tests C++ fueron adaptados a esa semántica move-only.
- **Cobertura modificada:** Bridge status, Process unary handlers, Mailbox callbacks, DataStore Get callback y AEAD chunk sink; tests host y sketches de ejemplo actualizados.
- **Validación:** el PR está abierto. Al actualizar esta sección no hay runs ni status checks de CI reportados para el HEAD actual; por tanto, la compilación AVR/host y los tests todavía no están validados. No marcar esta etapa como cerrada hasta obtener CI verde y revisar cualquier regresión.
- **Snapshot histórico de residuos de PR #171:** la lista de APIs ETL pendiente en aquella fecha quedó supersedida por PR #177. La FSM actual es `BridgeFsm`, con transiciones explícitas y tests de regresión en `test_fsm_mutual_auth.cpp`; no debe volver a introducirse ETL.

## Actualización de migración Bazel — 30 de noviembre de 2026

- **AVR Port PR #36–#40:** todos están mergeados en `main`. Los exports públicos de Chrono, Log, Assert, Metric y la regla Bazel de `pw_transfer` ya forman parte del port. La validación de cada backend debe seguir basándose en los jobs AVR/CRC y no en la mera presencia de los targets.
- **Bridge PR #172:** consume los targets públicos de Chrono y Log y el target cooperativo `pw_transfer` del AVR port. Se eliminó el adaptador Bridge `tools/bazel/avr_pigweed_host.bzl`; el gitlink debe fijarse al HEAD integrado del AVR port, no a una rama de PR ya mergeada. El CI del HEAD sincronizado está pendiente.
- **Propiedad del build:** la regla de repositorio para el upstream `pw_transfer` queda mantenida por el AVR port; Bridge solo la consume. No debe reintroducirse copia/parche de fuentes en el Bridge.
- **AVR Port Bazel:** toolchain, firmware, probes, test runner, SimAVR, exportación y reportes pertenecen al grafo Bazel del submódulo fijado; no hay CMake que retirar en ese árbol.
- **Pendiente Bridge:** convertir el probe `pw_transfer_compile` a Bazel y retirar los pasos Arduino CLI equivalentes; reducir después el staging manual de Pigweed y el grafo manual de clang-tidy.
- **Secuencia obligatoria:** demostrar equivalencia de cada consumidor → migrarlo a Bazel → retirar el camino antiguo → validar el grafo limpio y CI. No eliminar la compilación Arduino CLI de sketches independientes mientras siga siendo su único test de compatibilidad Arduino.
- **Regla de eliminación:** no retirar el build Arduino CLI de ejemplos independientes ni el probe `pw_transfer_compile` hasta que Bazel cubra exactamente sus consumidores y salidas.


## Actualización consolidada de arquitectura y Bazel — 5 de diciembre de 2026 (Bridge PR #177)

Esta sección agrega los pendientes verificados contra el HEAD actual de Bridge PR #177. Prevalece sobre estados anteriores de este documento cuando describan como actual una arquitectura o un build system que el PR ya modificó. La existencia de targets o fuentes no equivale a build enlazado ni a validación funcional.

### 1. Gateway: OpenSSL → wolfSSL

- **Estado en `main`:** pendiente de integrar Bridge PR #177.
- **Estado en PR #177:** el target Bazel incorpora wolfSSL 5.9.4 y elimina los linkopts de OpenSSL; las pruebas de TLS/mTLS, X.509, SPIFFE URI-SAN y ACL están presentes.
- **Validación del HEAD sincronizado:** cada nuevo commit del PR cancela las ejecuciones previas por la política latest-only. La ejecución vigente debe consultarse en los checks del HEAD actual; no reutilizar resultados de runs cancelados. No declarar build/link, TLS ni empaquetado completados hasta que finalicen los pasos Gateway Bazel, TLS, packaging y OCI.
- **Pendiente:** corregir cualquier fallo concreto del job; comprobar que el binario final no enlaza OpenSSL y que el paquete/runtime contiene únicamente las bibliotecas necesarias. Ejecutar y verificar TLS 1.3, mTLS, validación X.509, SPIFFE URI-SAN, identidades inválidas y ACL.

### 2. Eliminar selección de arquitectura del código común

- **Estado en esta actualización:** `hal.cpp` ya no contiene selección de arquitectura; `ArchTraits.h` fue eliminado. Los archivos `platform_avr.cpp`, `platform_esp32.cpp` y `platform_host.cpp` se seleccionan en `mcubridge-library-arduino/BUILD.bazel` mediante `select()`; las guardas de macros quedan solo en esos archivos para compatibilidad con la compilación Arduino CLI de ejemplos. Pendiente CI verde y revisión de que no se compilen implementaciones duplicadas.
- **Pendiente:** verificar en CI los tres grafos (host, AVR y ESP32-S3), revisar las acciones de compilación y confirmar que Bazel incluye exactamente un archivo de plataforma por target. Mantener en código común únicamente contratos realmente portables.
- **Restricción:** no borrar indiscriminadamente todos los `#if`; conservar condicionales de compilación que sean necesarios por límites reales del lenguaje, SDK o cabeceras, pero no usarlos como un segundo sistema de selección de backends. No crear HAL alternativos ni backends paralelos cuando Pigweed upstream o el AVR port ya proporcionen la implementación.

### 3. SAMD21: distinguir compilación portable de firmware soportado

- **Estado:** parcial. PR #177 tiene toolchain ARMv6-M y el target `//tools/bazel:samd21_pigweed_portable_probe`; el probe comprueba APIs Pigweed portables y que su grafo no dependa de `avr_pigweed_port`.
- **Límite:** ese target no compila ni enlaza el firmware Bridge completo, no valida drivers periféricos ni prueba funcionamiento en una placa SAMD21. Los jobs de emulación Renode/Fleet Mesh que estén deshabilitados tampoco constituyen validación.
- **Decisión de alcance actual:** SAMD21 queda como probe de APIs Pigweed portable ARMv6-M, no como target de firmware Bridge. Para reintroducirlo hacen falta build/link completo, selección de drivers reales GPIO/ADC/SPI/I²C/UART, pruebas automatizadas y validación física; no se debe crear un backend local para simular soporte Pigweed inexistente.

### 4. Toolchains, scripts y consumidores de build

- **Estado:** parcial. PR #177 hace que los jobs Bazel generen los artefactos AVR y ESP32-S3 usados por SimAVR/QEMU y reportes, pero siguen existiendo consumidores de rutas Arduino CLI y scripts de toolchain.
- **Pendiente:** construir un inventario productor → artefacto → consumidor para `compile_firmware.sh`, `arduino_toolchains.sh`, `ci_arduino.sh`, clang-tidy, probes, emuladores, ejemplos y reportes. Migrar cada consumidor a artefactos/acciones Bazel antes de retirar el script o la ruta antigua.
- **Regla de retirada:** Bazel debe producir los ELF/binarios de firmware de producción y los reportes deben derivarse de esos mismos ELF. No eliminar Arduino CLI mientras siga siendo el único test de compatibilidad de sketches/ejemplos independientes; sí retirar builds duplicados de firmware productivo cuando Bazel cubra exactamente sus salidas y consumidores.

### 5. Documentación y evidencia de validación

- **Estado:** esta sección y el manual de seguridad se están sincronizando con la integración #55/#56 y la política de STL consolidada. Permanecen secciones históricas que explican migraciones previas; no deben interpretarse como estado actual cuando contradigan las tablas de estado y esta actualización.
- **Pendiente:** actualizar ADR-0002/ADR-0003, README y documentación de build para reflejar una única arquitectura: Pigweed upstream como implementación canónica, AVR port como propietario de adaptaciones AVR y Bazel como build de firmware. Eliminar afirmaciones de soporte/validación que no estén respaldadas por CI o hardware.
- **Evidencia mínima por plataforma:** build y link completos del firmware AVR Mega 2560 y ESP32-S3; build completo SAMD21 solo si se mantiene como plataforma soportada; Gateway wolfSSL enlazado y pruebas TLS/mTLS; artefactos SimAVR/QEMU derivados de Bazel; pruebas de contrato/telemetría y, por separado, validación física de UART/HDLC, periféricos, timers y persistencia del boot epoch.

### 6. ETL → Pigweed: retirada de dependencias y controles residuales

- **Estado de código en PR #177:** el target Bazel ya no declara `@etl`; la FSM MCU está implementada como `bridge::fsm::BridgeFsm` con transiciones explícitas. El check `tools/ci/check_avr_pigweed_upstream_only.sh` inspecciona firmware, ejemplos, tests, stubs y fuentes/targets C++ de `third_party/avr_pigweed_port`, además de los metadatos de dependencias, para impedir includes/símbolos ETL.
- **Limpieza completada en esta actualización:** se retiró ETL de las tres instalaciones Arduino CLI del workflow CI; se eliminó `Embedded_Template_Library` de `requirements/runtime.toml`; se quitó el mapeo `ETL_VERSION` del sincronizador; el check de arquitectura ahora también inspecciona manifiesto, sincronizador y workflow; se añadió una prueba para impedir que ETL vuelva a entrar como dependencia de build/CI.
- **Configuración y documentación sincronizadas:** se quitaron macros e include paths ETL de los archivos clangd, el namespace ETL de la configuración clang-tidy, las reglas/documentos que recomendaban APIs ETL y las afirmaciones de uso de ETL en README, SECURITY, PROTOCOL y manual de seguridad.
- **Criterio de cierre:** el check reforzado y los tests de sincronización deben pasar en CI, incluido el barrido del AVR port y la detección del include umbrella `Embedded_Template_Library`. Las referencias históricas dentro de este plan pueden mencionar ETL para explicar la migración; no son dependencias de compilación. No reintroducir ETL para resolver una incompatibilidad: usar APIs upstream de Pigweed o C++ disponibles y compatibles con el target.

### Orden de ejecución y gates

1. Corregir y validar el build/link wolfSSL del Gateway; ejecutar el conjunto TLS/mTLS/X.509/SPIFFE.
2. Completar el inventario de condicionales y trasladar selección de plataforma a Bazel, sin duplicar backends.
3. Resolver el alcance de SAMD21 y producir evidencia de firmware completo si continúa soportado.
4. Migrar todos los consumidores de scripts/toolchains a Bazel y retirar únicamente caminos ya reemplazados.
5. Ejecutar el gate CI de ausencia de ETL y corregir cualquier referencia residual de build/CI antes de cerrar la migración.
6. Sincronizar ADRs y documentación con el estado realmente validado.

No cerrar un punto por tener un target, una fuente o una prueba de compilación parcial. Cada gate requiere build/link del artefacto que corresponda y tests de comportamiento; la validación física se registra aparte.

### 7. Consolidación de C++ standard library + Pigweed

**Objetivo: consolidar STL, no eliminarla.** La presencia de `std::array`, `std::string_view`, algoritmos estándar u otros componentes de la biblioteca estándar no constituye por sí misma una deuda. La migración debe eliminar implementaciones y dependencias duplicadas, mantener una política coherente entre plataformas y usar Pigweed cuando aporte una abstracción de sistema embebido superior o ya sea la API canónica del proyecto.

**Estado observado en PR #177:** Se reintrodujeron los algoritmos y contenedores STL en los HAL de plataforma (`std::array`, `std::fill`, `std::all_of`, `std::min`, `std::max`, `std::copy_n`) en lugar de mantener reemplazos manuales. El gate CI exige una sola dependencia directa AVR libstdc++ en `bridge_lib` y no prohíbe `std::`.
- `Bridge.h` / `Bridge.cpp` usan tipos estándar como `std::array` y `std::string_view`, además de algoritmos de `<algorithm>`.
- La integración AVR declara un único módulo `@avr_libstdcpp` procedente del AVR port; `bridge_lib` lo consume como dependencia directa solo en el target AVR, y el firmware lo hereda transitivamente. El probe del AVR port verifica headers C++20 reales; el build del Bridge debe verificar su uso efectivo en HAL y aplicación.
- Pigweed aporta contenedores y vistas como `pw::span`, `pw::Vector`, `pw::InlineQueue`, `pw::IntrusiveForwardList` y `pw::InlineFunction`. Deben conservarse donde ya son contratos Pigweed o donde sus límites/capacidades son relevantes.
- La auditoría de dependencias y el grafo real de Bazel todavía deben demostrar que no se mezclan runtimes, headers o ABI incompatibles entre toolchains.

**Trabajo pendiente de consolidación:**
1. Inventariar los usos de STL, Pigweed y cualquier tipo/algoritmo duplicado en Bridge, AVR port, Gateway y tests, separando código de producción de herramientas y pruebas host.
2. Definir una política por responsabilidad: STL para abstracciones estándar adecuadas y soportadas por cada toolchain; Pigweed para APIs y estructuras propias del ecosistema Pigweed; evitar aliases, wrappers o contenedores paralelos que solo repliquen cualquiera de las dos.
3. Verificar la implementación real de AVR libstdc++ y sus headers, símbolos, ABI y dependencias transitivas con el toolchain fijado. No asumir que toda API disponible en host existe o es viable en AVR.
4. Revisar contenedores dinámicos por su política de asignación y capacidad, no por pertenecer a STL. Mantener almacenamiento acotado en firmware donde lo exija el contrato de memoria; permitir STL dinámica en Gateway/host cuando corresponda.
5. Centralizar versiones, flags C++ y selección de toolchains en Bzlmod/Bazel. El Bridge y el AVR port deben consumir la misma integración estándar sin copias ni configuraciones divergentes.
6. Medir SRAM, Flash, stack, símbolos de asignación y tamaño de ELF por target; verificar PROGMEM/KATs para que los datos constantes no terminen copiados a SRAM.
7. Ejecutar builds y tests reales en AVR Mega 2560, ESP32-S3 y host. SAMD21 continúa siendo probe hasta disponer de firmware soportado y validado. Registrar por separado cualquier limitación de la biblioteca estándar de un toolchain.
8. Mantener gates de CI que detecten versiones divergentes, dependencias duplicadas, usos de heap no permitidos por el perfil del firmware y regresiones de ABI; **no** prohibir globalmente `std::` ni headers STL.

**Criterio de cierre:** una política única y documentada de STL/Pigweed, un solo runtime estándar coherente por target, grafo Bazel sin duplicaciones, firmware AVR enlazado con la biblioteca estándar prevista y métricas reproducibles de memoria. No se considera terminado por eliminar referencias a `std::`; tampoco se permite introducir implementaciones paralelas para evitar la STL.
