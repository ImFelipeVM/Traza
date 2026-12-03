# Traza — Diagrama de contexto y arquitectura base

**Estado:** Propuesta refinada para iniciar implementación  
**Fuentes:** Traza_Requirements_Reviewed.md y traza-domain-model.md  
**Alcance:** Primera versión móvil Android/iOS, multiempresa, producción, verificación, compensación, seguimiento de pagos y exportación XLSX.

## 1. Decisión arquitectónica principal

La aplicación móvil **no se conecta directamente a PostgreSQL**. El camino es:

Flutter (móvil) → HTTPS/JSON → API FastAPI → PostgreSQL

FastAPI es el único componente con acceso a la base de datos. Valida identidad, membresía, permisos de fábrica, reglas del dominio y transiciones permitidas antes de persistir. PostgreSQL se mantiene en una red privada. La app puede validar para responder rápido, pero esas validaciones son orientativas: el servidor siempre vuelve a validar y es la fuente de confirmación oficial.

## 2. Diagrama de contexto

```mermaid
flowchart LR
    subgraph People["Personas"]
        Employee["Empleado"]
        Receiver["Receptor autorizado"]
        Supervisor["Supervisor"]
        Owner["Owner"]
        Accountant["Contador"]
    end

    subgraph Traza["Sistema Traza"]
        Mobile["App móvil Flutter<br/>Android / iOS"]
        API["Backend Traza<br/>API FastAPI"]
        DB[("PostgreSQL<br/>datos multiempresa")]
        Worker["Procesador de tareas<br/>notificaciones y exportaciones"]
    end

    Push["Servicio push<br/>FCM / APNs"]
    Accounting["Proceso contable de fábrica<br/>recibe archivo XLSX"]

    Employee -->|"registrar contribuciones; consultar historial propio"| Mobile
    Receiver -->|"revisar contribuciones asignadas"| Mobile
    Supervisor -->|"resolver rechazos y seguir producción"| Mobile
    Owner -->|"configurar fábrica, roles y operaciones"| Mobile
    Accountant -->|"consultar compensaciones y pagos"| Mobile

    Mobile -->|"HTTPS: autenticación, consultas y comandos<br/>cola local offline para contribuciones"| API
    API -->|"consultas y transacciones validadas"| DB
    DB -->|"resultados"| API
    API -->|"respuestas, conflictos y estado de sincronización"| Mobile

    API -->|"trabajos y eventos durables"| DB
    Worker -->|"lee trabajos y actualiza resultados"| DB
    Worker -->|"envío push cuando esté configurado"| Push
    Push -->|"aviso al dispositivo"| Mobile
    API -->|"genera XLSX autorizado"| Accountant
    Accountant -->|"importación manual fuera de Traza"| Accounting
```

Las personas usan la app; la app solo conoce la API; la API y el procesador tienen acceso privado a PostgreSQL. La integración contable inicial es exportar un archivo e importarlo fuera de Traza, no una conexión directa entre sistemas.

## 3. Componentes y responsabilidades

| Componente | Responsabilidad |
|---|---|
| **App Flutter** | Interfaz; sesión y selector de fábrica; formularios; caché; almacenamiento local durable de contribuciones pendientes; cola de sincronización; mostrar claramente pendiente, confirmado o requiere atención. |
| **API FastAPI** | Autenticación y autorización; contexto de fábrica; endpoints; reglas; validación; transacciones; idempotencia; auditoría; consultas y exportaciones. No confía en permisos ni cálculos enviados por el cliente. |
| **PostgreSQL** | Fuente oficial de verdad; cuenta global y datos de fábrica; integridad relacional; restricciones; aislamiento por fábrica e historial. Accesible solo desde backend y procesador. |
| **Procesador asíncrono** | Push y tareas que no deben retrasar una petición. Guardar los trabajos/outbox en PostgreSQL evita perder eventos después de confirmar una transacción. |
| **FCM / APNs** | Transporte push cuando el usuario lo habilita y el dispositivo lo permite. No es fuente de verdad; la bandeja in-app permanece en Traza. |
| **Exportación XLSX** | Archivo autorizado para el proceso contable. Incluye compensaciones calculadas de tareas completadas y el estado administrativo del pago; no ejecuta pagos ni integra directamente software contable. |

## 4. Flujos principales

### 4.1 Cuenta, fábrica y membresía

1. El usuario crea una cuenta global. Eso no implica pertenecer a una fábrica.
2. Al crear una fábrica, la API crea en una sola transacción la fábrica, la membresía del creador y su rol Owner inicial.
3. Las invitaciones directas o por enlace quedan pendientes hasta su aceptación. Solo entonces se crea o activa la membresía.
4. Cada petición selecciona una fábrica y la API comprueba membresía activa y permiso requerido dentro de esa fábrica.

Identidad es global; membresías, roles y permisos son por fábrica. Las referencias operativas apuntan a la membresía de fábrica, no solo a un user_id global.

### 4.2 Contribución online/offline

1. La app guarda localmente una contribución con UUID, fábrica seleccionada, operación, cantidad, autor y receptor. La muestra como **pendiente de sincronizar**, nunca como registro oficial.
2. Al recuperar conexión, la envía con una clave de idempotencia. Reintentar el mismo UUID no crea otra contribución.
3. Antes de aceptar una contribución, la API valida sesión, membresía/permisos, estado de operación, receptor autorizado y cupo disponible. En servidor valida el total acumulado contra la cantidad planificada de la operación y que esa cantidad no exceda el máximo configurado por fábrica; el valor inicial es 10.000 unidades por operación.
4. En una transacción, crea contribución, auditoría y avisos requeridos. Solo tras confirmar responde **registrada**; la app conserva su copia hasta recibir esa respuesta.
5. Si hay conflicto, el servidor devuelve causa y estado vigente. La app conserva el registro local y presenta cómo resolverlo; no lo descarta silenciosamente.

Un envío idéntico con el mismo UUID devuelve el resultado existente. El mismo identificador con distinto contenido se rechaza como conflicto. Una corrección de algo ya enviado debe ser explícita y auditable. Si se sincroniza un lote, la respuesta debe indicar éxito o rechazo por cada UUID.

### 4.3 Verificación y rechazo

1. El receptor consulta contribuciones asignadas a él y de fábricas donde tiene acceso.
2. La API guarda decisión, actor, hora del servidor y motivo si aplica. El historial se conserva; una reapertura no borra decisiones anteriores.
3. Las contribuciones aprobadas pueden considerarse para la compensación, pero no se calcula ni liquida compensación hasta que la tarea u operación correspondiente esté completada.
4. Rechazada: requiere intervención obligatoria del Supervisor, sin depender de preferencias de notificación.
5. El empleado recibe el resultado. El Supervisor registra disposición, como corrección o repetición. El empleado no reenvía directamente hasta que la intervención permita continuar.

Las notificaciones in-app nacen de cambios confirmados. Push es auxiliar y reintentable; un fallo de FCM/APNs no revierte una verificación guardada.

### 4.4 Eventos especiales y compensación económica

1. Owner o Supervisor registra el evento, la orden y operación asociadas, participantes y cantidad física total producida.
2. La cantidad total se conserva en el evento y en su contribución agregada para verificación. **No se divide ni asigna como cantidad física individual a los participantes.**
3. La contribución agregada pasa por el mismo flujo de verificación que las contribuciones normales.
4. Solo cuando la operación/tarea está completada y sus contribuciones aplicables fueron verificadas, la API calcula la compensación según las reglas vigentes de la fábrica.
5. Para un evento especial, las reglas de fábrica distribuyen el **importe económico** entre los participantes. La distribución equitativa puede ser el método inicial. La asignación monetaria registra participante, importe y regla utilizada; no cambia la cantidad física del evento.

El cálculo detallado de cada participante debe poder consultarse y auditarse. La forma de redondear importes monetarios que no se dividan exactamente sigue pendiente.

### 4.5 Compensaciones, pagos y exportación

1. Al completarse una tarea u operación, el backend genera compensaciones solo para contribuciones aprobadas y participantes a quienes corresponda un importe según las reglas de fábrica. No se crean cálculos anticipados para operaciones incompletas.
2. Cada resultado conserva referencia a la tarea/operación completada, participante, base de cálculo, contribuciones verificadas, versión de regla aplicada, moneda, importe y momento del cálculo. En eventos especiales conserva además la regla de distribución económica y el importe asignado a cada participante.
3. Los reportes por periodo agregan compensaciones ya calculadas de tareas completadas; no calculan importes para tareas que siguen incompletas.
4. Payment conserva el estado administrativo del pago asociado a compensaciones calculadas. Traza no transfiere dinero.
5. El XLSX incluye importes calculados, periodo y estado de pago, filtrados por fábrica y permisos. La carga a contabilidad ocurre fuera de Traza.

Las reglas de tarifa, moneda, redondeo, periodo, ajustes posteriores y efectos de disputas sobre importes ya calculados aún requieren definición de negocio.

### 4.6 Cierre de órdenes y operaciones pendientes

1. Owner o Supervisor inicia el cierre de la orden. Si hay operaciones pendientes, la API/app advierte al usuario y exige una nota que explique su situación.
2. Al cerrar la orden, las operaciones pendientes pasan a estado **standby**. Permanecen incompletas; no se cancelan ni se cierran automáticamente.
3. El cierre de la orden registra actor, fecha/hora y nota en el historial.
4. Cerrar posteriormente una operación que quedó en standby es una acción separada, explícita y autorizada. Se conserva quién la realizó, cuándo y el motivo.
5. Según la regla existente, el cierre explícito de una operación pendiente/standby corresponde exclusivamente al Owner.

El estado standby no equivale a cancelada ni completada. La política para aceptar nuevas contribuciones en una operación standby aún debe confirmarse.

## 5. Límite de dominio recomendado

Relaciones orientativas para la API y el modelo lógico; no es aún el DDL de PostgreSQL.

```mermaid
erDiagram
    USER ||--o{ MEMBERSHIP : pertenece
    FACTORY ||--o{ MEMBERSHIP : incluye
    FACTORY ||--o{ ROLE : define
    ROLE }o--o{ PERMISSION : concede
    MEMBERSHIP }o--|| ROLE : tiene
    FACTORY ||--o{ INVITATION : emite
    FACTORY ||--o{ PRODUCTION_ORDER : gestiona
    PRODUCTION_ORDER ||--o{ PRODUCTION_OPERATION : contiene
    PRODUCTION_OPERATION ||--o{ CONTRIBUTION : recibe
    MEMBERSHIP ||--o{ CONTRIBUTION : registrador
    MEMBERSHIP ||--o{ CONTRIBUTION : receptor_asignado
    CONTRIBUTION ||--o{ VERIFICATION : historial
    PRODUCTION_ORDER ||--o{ SPECIAL_EVENT : agrupa
    SPECIAL_EVENT ||--o{ SPECIAL_EVENT_PARTICIPANT : participantes
    MEMBERSHIP ||--o{ SPECIAL_EVENT_PARTICIPANT : miembro
    SPECIAL_EVENT ||--o| CONTRIBUTION : cantidad_agregada_verificable
    MEMBERSHIP ||--o{ COMPENSATION : recibe_importe
    PRODUCTION_OPERATION ||--o{ COMPENSATION : tarea_completada
    SPECIAL_EVENT o|--o{ COMPENSATION : origen_evento
    COMPENSATION ||--o| PAYMENT : estado_pago
    CONTRIBUTION ||--o{ DISPUTE : puede_generar
    USER ||--o{ NOTIFICATION : recibe
```

- Toda entidad de fábrica lleva factory_id directa o indirectamente; las claves deben impedir enlazar registros de fábricas distintas.
- Contribution conserva registrador, receptor designado y cantidad física. En una contribución normal, el empleado que reporta es el registrador; en un SpecialEvent, el Owner o Supervisor que captura el evento registra una contribución agregada verificable con la cantidad total. Los participantes se relacionan con SpecialEvent, no con cantidades individuales de prendas.
- SpecialEvent conserva la cantidad total y sus participantes mediante SpecialEventParticipant. La distribución monetaria se refleja en Compensation por participante y referencia el evento/regla usada; no altera la producción registrada.
- Verification es historial con actor y resultado, porque una contribución puede reabrirse y verificarse de nuevo.
- Compensation representa un importe calculado para un participante a partir de una tarea/operación completada. Debe conservar detalle, versión de regla e importe para reproducir/auditar el cálculo. En un evento, cada participante que recibe parte económica tiene su propio detalle de compensación.
- Payment registra el estado administrativo de compensaciones ya calculadas; no es una transferencia bancaria. La cardinalidad y agrupación de pagos quedan sujetas a la decisión sobre pagos parciales.
- Disputas, anulaciones, reaperturas, cierres y cambios de pago dejan historial con actor, hora y motivo.

## 6. Reglas para PostgreSQL y seguridad

- **Sin acceso móvil:** credenciales SQL solo en backend/procesador; cifrar transporte con TLS y mantener secretos fuera del código.
- **Aislamiento multiempresa:** las tablas operativas incluyen factory_id. Usar claves foráneas compuestas o restricciones equivalentes para prevenir relaciones entre tenants. FastAPI deriva el contexto y lo contrasta con la membresía autenticada; no confía en un factory_id arbitrario del cliente.
- **RBAC servidor:** comprobar permisos en cada lectura y escritura. PostgreSQL RLS puede ser defensa adicional, no reemplazo de la autorización FastAPI. Si se usa, fijar contexto por transacción y limpiarlo al devolver conexiones al pool.
- **Límite configurable por fábrica:** almacenar en configuración de fábrica el máximo de unidades por operación, con valor inicial de 10.000. La configuración debe poder ajustarse en el futuro por una vía autorizada. Validar en backend, antes de aceptar una operación, que su cantidad planificada no supere el límite; validar también el total de contribuciones contra la cantidad definida para esa operación. El valor de Flutter es solo informativo. Quién puede cambiar el límite y cómo afecta operaciones ya creadas queda pendiente.
- **Concurrencia de cantidades:** validar cupo dentro de una transacción. Bloquear la fila de operación/capacidad o serializar de forma equivalente, volver a calcular contribuciones contabilizables y rechazar si exceden la cantidad de la operación. El máximo configurable también limita la cantidad planificada de la operación; no se reemplaza con un máximo por empleado. Definir qué estados reservan cupo; las contribuciones pendientes de verificación deben evitar sobreasignaciones concurrentes. El tratamiento de rechazadas, retiradas o disputadas sigue pendiente.
- **Idempotencia:** clave única de envío persistida en servidor. Mismo UUID y contenido devuelve resultado anterior; mismo UUID con distinto contenido es conflicto.
- **Compensación:** no insertar cálculo financiero para tarea/operación incompleta. Crear el detalle cuando se marque completada y estén verificadas las contribuciones que se incluirán. Guardar referencias/versiones de regla y base para auditoría. No recalcular automáticamente por cambios posteriores sin dejar ajuste/versionado auditable.
- **Auditoría:** cancelaciones, reaperturas, correcciones, cierre de órdenes, transición de operaciones a standby, cierres explícitos de operación y decisiones agregan eventos con actor, fecha/hora y nota/motivo aplicable.
- **Tiempo y dinero:** guardar instantes en UTC con timestamptz y presentar en zona de fábrica. Para dinero usar decimal exacto o unidades menores enteras, nunca float; persistir moneda y regla de redondeo.
- **Resiliencia:** migraciones de esquema versionadas; definir y probar respaldos/restauración antes de producción.

## 7. Superficie inicial de API (orientativa)

Los nombres no son aún un contrato cerrado. Los recursos de fábrica requieren token autenticado y contexto de fábrica.

| Área | Operaciones esperadas |
|---|---|
| Cuenta/sesión | Registro, login, renovación/cierre de sesión, perfil y fábricas accesibles. |
| Fábricas/membresías | Crear/listar/seleccionar; invitar, aceptar/rechazar; miembros y roles. |
| RBAC/configuración | Roles, permisos, plantillas, reglas de compensación, máximo de unidades por operación, resolución de incidentes y distribución económica de eventos. |
| Producción | Órdenes; cierre con advertencia y nota; operaciones con límite de cantidad; pasar pendientes a standby; cierre explícito de operación; cupos y monitoreo. |
| Contribuciones | Crear idempotente/sincronizar lote; historial propio; bandeja de receptor; correcciones auditadas. |
| Verificación/incidentes | Decidir; intervención de Supervisor; disputas, resolución y cambios históricos. |
| Compensación/pagos | Calcular únicamente al completar tarea/operación; consultar detalle y agregados por periodo; registrar estado de pago; ajustes autorizados. |
| Notificaciones/exportación | Bandeja in-app, marcar leída, registrar dispositivo push; solicitar/descargar XLSX autorizado con compensaciones calculadas y estados de pago. |

## 8. Diferencias y decisiones por cerrar

No bloquean el diagrama, pero afectan estados, restricciones y aceptación:

1. **Estado de pago:** el modelo dice pendiente/pagado y RF-18 dice Pending/Completed. Elegir vocabulario y definir si existen pagos parciales; el diagrama plantea un estado administrativo asociado a importes ya calculados.
2. **Cierres:** RF-36 permite que Owner y Supervisor cierren la orden, con nota si quedan operaciones pendientes. El dominio y RF-38 reservan al Owner el cierre explícito de una operación pendiente. Se mantiene esa diferencia: cierre de orden por Owner/Supervisor; cierre de operación en standby solo Owner.
3. **Límite de 10.000:** se adopta como valor inicial configurable por fábrica, aplicado a la cantidad planificada por operación. Definir quién puede cambiarlo y qué ocurre con operaciones existentes si el límite se reduce.
4. **Capacidad:** definir si contribuciones rechazadas, retiradas o disputadas consumen cantidad, cómo ajustar capacidad tras registros y qué estado impide nuevas contribuciones.
5. **Completitud:** definir qué condición marca una operación/tarea completada y qué conjunto de contribuciones verificadas entra al cálculo. No se genera compensación antes de ese punto.
6. **Eventos especiales:** se aclara que la cantidad física es agregada y la compensación se reparte en dinero. Definir redondeo monetario para importes que no se dividan exactamente y cómo se obtiene el importe base según reglas de fábrica.
7. **Corrección después de liquidación:** quién puede reabrir/anular y qué ocurre con compensaciones calculadas o pagadas.
8. **Cierre de orden con standby:** definir si se permiten nuevas contribuciones mientras una operación está en standby y cómo se reanuda si procede.
9. **Autenticación/privacidad:** política de credenciales o proveedor, recuperación, expiración/revocación de sesión, consentimiento push y retención. La aplicación legal colombiana requiere validación legal antes del despliegue.
10. **Suscripción:** definir límites y estados de plan, expiración y acceso a exportaciones. No confundir plan mensual con rol Owner.
11. **Modo offline:** el requisito cubre registrar contribuciones. Precisar si operaciones pueden seleccionarse/consultarse desde caché y cuánto desfase se permite.

## 9. Orden sugerido de implementación

1. Cuenta/sesión, fábrica, membresía, roles y aislamiento multiempresa.
2. Órdenes, límite configurable de cantidad, operaciones y contribuciones online; validación transaccional de cupos.
3. Receptor, verificación, intervención obligatoria de Supervisor, auditoría y notificaciones in-app.
4. Almacenamiento local, outbox y sincronización idempotente con conflictos visibles.
5. Eventos especiales con cantidad física agregada y distribución económica por participante, siguiendo el flujo de verificación.
6. Cálculo por tarea/operación completada, detalle auditable, pagos administrativos y XLSX.
7. Push, configuración avanzada de disputas, suscripción y endurecimiento operativo.

## 10. Criterio de implementación

PostgreSQL a través de FastAPI es la fuente de verdad. Una intención guardada en el teléfono puede mostrarse antes de sincronizar, pero solo un comando aceptado por el servidor cambia el estado oficial. Cada comando valida autorización y estado actual, aplica transición en una transacción y guarda auditoría. La cantidad máxima configurable se valida en servidor; las cantidades físicas de eventos no se distribuyen; la compensación solo nace al completar tarea/operación y después de verificar sus contribuciones aplicables. Cerrar la orden con pendientes requiere nota y las deja en standby; cerrar una operación posteriormente es un acto separado y autorizado. Los XLSX reflejan cálculos ya generados y pagos administrativos, sin ejecutar transferencias.



