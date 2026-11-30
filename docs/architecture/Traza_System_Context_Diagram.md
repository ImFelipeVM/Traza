# Traza — Diagrama de contexto y arquitectura base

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
| **Exportación XLSX** | Archivo autorizado para el proceso contable. No ejecuta pagos ni integra directamente software contable. |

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
3. La API valida sesión, membresía/permisos, estado de operación, receptor autorizado y cantidad disponible.
4. En una transacción, crea contribución, auditoría y avisos requeridos. Solo tras confirmar responde **registrada**; la app conserva su copia hasta recibir esa respuesta.
5. Si hay conflicto, el servidor devuelve causa y estado vigente. La app conserva el registro local y presenta cómo resolverlo; no lo descarta silenciosamente.

Un envío idéntico con el mismo UUID devuelve el resultado existente. El mismo identificador con distinto contenido se rechaza como conflicto. Una corrección de algo ya enviado debe ser explícita y auditable. Si se sincroniza un lote, la respuesta debe indicar éxito o rechazo por cada UUID.

### 4.3 Verificación y rechazo

1. El receptor consulta contribuciones asignadas a él y de fábricas donde tiene acceso.
2. La API guarda decisión, actor, hora del servidor y motivo si aplica. El historial se conserva; una reapertura no borra decisiones anteriores.
3. Aprobada: puede incluirse en compensación. Rechazada: requiere intervención obligatoria del Supervisor, sin depender de preferencias de notificación.
4. El empleado recibe el resultado. El Supervisor registra disposición, como corrección o repetición. El empleado no reenvía directamente hasta que la intervención permita continuar.

Las notificaciones in-app nacen de cambios confirmados. Push es auxiliar y reintentable; un fallo de FCM/APNs no revierte una verificación guardada.

### 4.4 Compensación, pago y exportación

1. La API calcula un periodo con contribuciones aprobadas y la versión de reglas de remuneración aplicable.
2. Guarda una liquidación reproducible: periodo, miembro, moneda, detalle/base de contribuciones, versión de regla, total y fecha. Recálculos y ajustes posteriores agregan versiones o ajustes auditables; no sobrescriben sin rastro.
3. El usuario autorizado registra el estado administrativo de pago. Traza no mueve dinero.
4. Se genera un XLSX filtrado por fábrica y permisos. La carga a contabilidad ocurre fuera de Traza.

Tarifas, redondeo, periodos, moneda y efectos de disputas sobre compensaciones aún requieren definición de negocio.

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
    MEMBERSHIP ||--o{ CONTRIBUTION : registra
    MEMBERSHIP ||--o{ CONTRIBUTION : verifica_asignada
    CONTRIBUTION ||--o{ VERIFICATION : historial
    PRODUCTION_ORDER ||--o{ SPECIAL_EVENT : agrupa
    SPECIAL_EVENT ||--o{ CONTRIBUTION : origina
    CONTRIBUTION ||--o{ DISPUTE : puede_generar
    MEMBERSHIP ||--o{ COMPENSATION : liquida
    COMPENSATION ||--o{ PAYMENT : registra
    USER ||--o{ NOTIFICATION : recibe
```

- Toda entidad de fábrica lleva factory_id directa o indirectamente; las claves deben impedir enlazar registros de fábricas distintas.
- Contribution conserva autor y receptor designado. Verification debe ser historial con actor y resultado, porque una contribución puede reabrirse y verificarse de nuevo.
- SpecialEvent conserva participantes, operación y cantidad total. Sus contribuciones generadas siguen el flujo normal y guardan la relación al evento.
- Disputas, anulaciones, reaperturas, correcciones de tareas y cambios de pago dejan historial inmutable con actor, hora y motivo.
- Compensaciones conservan detalle suficiente para explicar el total aunque cambien reglas futuras.

## 6. Reglas para PostgreSQL y seguridad

- **Sin acceso móvil:** credenciales SQL solo en backend/procesador; cifrar transporte con TLS y mantener secretos fuera del código.
- **Aislamiento multiempresa:** las tablas operativas incluyen factory_id. Usar claves foráneas compuestas o restricciones equivalentes para prevenir relaciones entre tenants. FastAPI deriva el contexto y lo contrasta con la membresía autenticada; no confía en un factory_id arbitrario del cliente.
- **RBAC servidor:** comprobar permisos en cada lectura y escritura. PostgreSQL RLS puede ser defensa adicional, no reemplazo de la autorización FastAPI. Si se usa, fijar contexto por transacción y limpiarlo al devolver conexiones al pool.
- **Concurrencia de cantidades:** no proteger el cupo con una comprobación de Flutter. En una transacción, bloquear la fila de operación/capacidad o serializar de forma equivalente, recalcular cantidad y rechazar si excede el máximo. Definir qué estados reservan cantidad; recomendación inicial: contar contribuciones registradas no anuladas, incluso pendientes de verificación.
- **Idempotencia:** clave única de envío persistida en servidor. Mismo UUID y contenido devuelve resultado anterior; mismo UUID con distinto contenido es conflicto.
- **Auditoría:** cancelaciones, reaperturas, correcciones y decisiones agregan eventos con motivo y actor; no borrar físicamente registros financieros/operativos.
- **Tiempo y dinero:** guardar instantes en UTC con timestamptz y presentar en zona de fábrica. Para dinero usar decimal exacto o unidades menores enteras, nunca float; persistir moneda y regla de redondeo.
- **Resiliencia:** migraciones de esquema versionadas; definir y probar respaldos/restauración antes de producción.

## 7. Superficie inicial de API (orientativa)

Los nombres no son aún un contrato cerrado. Los recursos de fábrica requieren token autenticado y contexto de fábrica.

| Área | Operaciones esperadas |
|---|---|
| Cuenta/sesión | Registro, login, renovación/cierre de sesión, perfil y fábricas accesibles. |
| Fábricas/membresías | Crear/listar/seleccionar; invitar, aceptar/rechazar; miembros y roles. |
| RBAC/configuración | Roles, permisos, plantillas, reglas de compensación, resolución de incidentes y distribución de eventos. |
| Producción | Órdenes, cierre, operaciones, cierre explícito de operación, cupos y monitoreo. |
| Contribuciones | Crear idempotente/sincronizar lote; historial propio; bandeja de receptor; correcciones auditadas. |
| Verificación/incidentes | Decidir; intervención de Supervisor; disputas, resolución y cambios históricos. |
| Compensación/pagos | Calcular periodo; consultar detalle; registrar pendiente/completado; ajustes autorizados. |
| Notificaciones/exportación | Bandeja in-app, marcar leída, registrar dispositivo push; solicitar/descargar XLSX autorizado. |

## 8. Diferencias y decisiones por cerrar

No bloquean el diagrama, pero afectan estados, restricciones y aceptación:

1. **Estado de pago:** el modelo dice pendiente/pagado y RF-18 dice Pending/Completed. Elegir vocabulario y definir si existen pagos parciales; hoy el modelo sugiere un estado por compensación.
2. **Cierres:** RF-36 permite que Owner y Supervisor cierren la orden, con nota si quedan operaciones pendientes. El dominio y RF-38 reservan al Owner el cierre explícito de una operación pendiente. Son actos distintos; confirmar política para orden cerrada con operaciones pendientes.
3. **Capacidad:** definir si rechazadas, retiradas o disputadas consumen cantidad; cómo ajustar capacidad tras registros; qué estado impide contribuciones.
4. **Reparto de evento:** cantidades indivisibles requieren residuo determinista o ajuste manual auditado. No perder ni crear cantidad.
5. **Corrección después de liquidación:** quién puede reabrir/anular y qué ocurre con compensaciones calculadas o pagadas.
6. **Autenticación/privacidad:** política de credenciales o proveedor, recuperación, expiración/revocación de sesión, consentimiento push y retención. La aplicación legal colombiana requiere validación legal antes del despliegue.
7. **Suscripción:** definir límites y estados de plan, expiración y acceso a exportaciones. No confundir plan mensual con rol Owner.
8. **Modo offline:** el requisito cubre registrar contribuciones. Precisar si operaciones pueden seleccionarse/consultarse desde caché y cuánto desfase se permite.

## 9. Orden sugerido de implementación

1. Cuenta/sesión, fábrica, membresía, roles y aislamiento multiempresa.
2. Órdenes, operaciones y contribuciones online; validación transaccional de cantidades.
3. Receptor, verificación, intervención obligatoria de Supervisor, auditoría y notificaciones in-app.
4. Almacenamiento local, outbox y sincronización idempotente con conflictos visibles.
5. Eventos especiales que producen contribuciones por el flujo común.
6. Reglas de compensación versionadas, pagos administrativos y XLSX.
7. Push, configuración avanzada de disputas, suscripción y endurecimiento operativo.

## 10. Criterio de implementación

PostgreSQL a través de FastAPI es la fuente de verdad. Una intención guardada en el teléfono puede mostrarse antes de sincronizar, pero solo un comando aceptado por el servidor cambia el estado oficial. Cada comando valida autorización y estado actual, aplica transición en una transacción, guarda auditoría y prepara avisos de forma durable. Esta base es coherente con la lógica móvil y SQL, sin fijar prematuramente las fórmulas de remuneración pendientes.

