
# TRAZA Operations Requirements

## 1. Problem Statements

### 1.1 Background

Many manufacturing companies operate under a piece-rate compensation system, in which the amount paid is calculated according to the production operations completed by each individual.

Managing these operations through paper-based methods or disconnected tools creates administrative challenges, particularly when tracking individual production contributions and calculating compensation.

Companies need a reliable way to record production activity, identify who performed each operation, monitor production progress, and calculate individual compensation.

### 1.2 The Problem

Traditional production-tracking methods present several limitations:

- **Lack of traceability:** It can be difficult to determine who performed a specific operation, when it was completed, and what quantity was reported.
- **Administrative workload:** Supervisors and management must spend considerable time recording and consolidating production activities.
- **Calculation errors:** Manually calculating individual compensation increases the risk of human error.
- **Limited visibility:** Management may lack reliable information about completed, pending, or disputed production activities.
- **Information fragmentation:** Production records and accounting information may be stored in separate systems.

These limitations can affect operational efficiency, information reliability, and transparency in the compensation process.

### 1.3 Proposed Solution

Traza is a digital production management and traceability system designed to centralize the registration, monitoring, and administration of manufacturing operations.

The system provides a shared production interface through which Operators can independently register their production contributions. Each factory is responsible for providing and implementing the physical device, which may be a tablet, computer, or another suitable screen.

Operators identify themselves using a factory-specific identification code and a personal numeric PIN. Once authenticated, they can select an available production operation, enter the quantity completed, and submit their contribution.

Operators do not require individual Traza administrative accounts, email addresses, or administrative passwords. Their production identity is represented through a factory-specific Operator record.

The system records the Operator associated with each contribution, the operation performed, the reported quantity, and the corresponding date and time.

Any Operator may register contributions to available operations without requiring prior individual assignment by an Owner or Supervisor. The standard production workflow does not require another person to receive or verify a contribution.

Contributions are considered valid for compensation immediately after successful registration. Operators cannot modify submitted contributions. Authorized management personnel may correct inaccurate records, provided that the original information and the complete correction history remain available.

Owners and, optionally, Supervisors use authenticated administrative accounts to manage factories, Operators, production orders, operations, compensation rules, and administrative workflows.

A single administrative account may belong to multiple factories and may be used across multiple devices. Membership, roles, and permissions are scoped to each factory.

Traza calculates individual compensation according to each Operator's eligible recorded contributions and the compensation rules configured by the factory. A Corte de producción (Production Cut) is this calculation for an Operator's eligible contributions in a defined period. It is an operational compensation calculation, not labor payroll or a labor-law settlement.

Each factory configures its own IANA time zone, Production Cut cadence, and payment cadence. Cut and payment cadences are independent. Weekly and every-two-week periods are common examples, not an exhaustive list or a universal schedule. Each cadence has a reference date (anchor). Periods include their start and exclude their end. The actual time-zone-aware start and end are stored with each CompensationStatement; later configuration changes do not alter those historical periods. The Owner may request a calculation and record payments manually. Traza does not schedule automatic generation, transfer money, reserve balances, or block payments that exceed compensation.

Compensation adjustments must be recorded separately from the original calculation. The system must preserve the original amount and document the adjustment amount, reason, responsible user, and date and time.

The initial version will support the export of production and payment-related information in `.xlsx` format for subsequent use in the company's accounting processes. It will also provide individual compensation reports in PDF format.

Direct integration with accounting software and bank transfers are not part of the initial scope.

The system must support limited offline contribution registration when the necessary information is already available locally and the operation does not depend on unavailable server-side information.

Traza will also provide authorized management users with a graphical dashboard for analyzing production and business performance metrics. The dashboard is intended to support management decisions, not to replace every existing factory process.

### 1.4 The Project Vision

Traza aims to become a reliable digital platform for managing production operations in manufacturing environments, improving traceability, administrative efficiency, and transparency in individual compensation.

The system intends to adapt to different manufacturing companies through configurable workflows, roles, permissions, compensation rules, and factory-specific Production Cut and payment cadences.

Traza is designed as a management and traceability tool that supports existing factory processes rather than attempting to replace every administrative or operational activity.

### 1.5 Production Corrections, Compensation Adjustments, and Configurability

Authorized users may correct eligible production contributions and register compensation adjustments independently of any discrepancy-resolution workflow. Operators cannot change submitted contributions. Corrections and adjustments must preserve the original information and record the responsible user, reason, date, time, and relevant before/after values. Compensation adjustments remain separate from the original calculation and statement.

Manufacturing companies may have different organizational structures and operational policies. Traza must provide a configurable environment that adapts to each company's requirements. The Owner defines operational rules, assigns responsibilities, and configures the factory's administrative and compensation procedures. The system preserves the history of relevant actions for traceability and review.

A discrepancy-resolution or record-reconciliation workflow is outside the current scope.

### 1.6 Future Payroll and Labor Obligations — Low Priority

Payroll and labor-obligation management is a future, separate capability; it is not part of the initial Production Cut scope. It must calculate, when requested by the Owner, the labor values applicable to each worker under the factory's country and jurisdiction. It must not assume a universal contribution percentage or replace the factory's legal compliance responsibilities.

The future capability must support factory-specific country and jurisdiction settings and commonly used concepts and parameters preloaded for the applicable legislation. Owners may customize only parameters that the applicable rules permit. Calculations must distinguish worker remuneration, worker-paid deductions, social benefits, employer contributions and obligations, and estimated factory labor cost.

The Owner will request each calculation; Traza will not impose a recurring payroll-calculation schedule. Accumulated information must support per-Operator queries. Each historical calculation must preserve the parameters and rules used at generation, and later configuration changes must not alter it. Parameters must have effective dates and associated calculation rules so the capability can adapt to different jurisdictions.

This capability is a calculation and tracking aid. Choosing when to generate a calculation does not extend legal deadlines, defer obligations, or replace legal compliance.

---

## 2. Target Users

Traza is designed for manufacturing companies that require a centralized system to manage production operations, individual contributions, compensation, and payment-related information.

The system distinguishes between people who register production contributions and users who have administrative access to the application.

### 2.1 Operator

Operators are individuals identified within a factory's production records.

- Operators do not require individual Traza administrative accounts.
- Operators do not authenticate using personal email addresses or administrative passwords.
- Each Operator is identified through a factory-specific identification code and a personal numeric PIN.
- Operators use the production interface to register their own contributions.
- Operators can select available production operations and report completed quantities.
- Operators do not require prior individual assignment to an operation.
- Operators do not receive or verify contributions from other Operators through the standard workflow.
- Operators cannot modify submitted contributions.
- Operators may independently maintain their own production records outside Traza.

The term Operator is used as product terminology and does not establish the legal nature of the relationship between the factory and the individual.

### 2.2 Supervisor

Supervisors are authenticated users responsible for overseeing production activities and managing operational workflows according to the permissions assigned by the Owner.

- Supervisor accounts are optional for each factory.
- A factory may operate without implementing the Supervisor role.
- Supervisors can manage production orders, operations, production monitoring, and operational incidents according to their permissions.
- Supervisors may correct eligible production contributions when authorized.
- Supervisors cannot access permissions reserved exclusively for the Owner.

### 2.3 Owner

The Owner has administrative control over the factory within Traza.

This includes:

- Creating and managing factories.
- Managing Operator records and credentials.
- Configuring production workflows.
- Managing administrative users and roles.
- Assigning permissions.
- Configuring compensation rules.
- Reviewing Production Cut results and PDF reports.
- Recording and tracking payments manually.
- Overseeing production activities.
- Configuring the factory's Production Cut and payment cadence.
- Accessing business performance metrics and dashboards according to permissions.

An authenticated user who creates a factory automatically becomes its Owner.

The Owner must have all permissions available to the Supervisor role, in addition to Owner-exclusive permissions.

### 2.4 Accountant

Accountants interact with an interface focused on financial and payment-related information.

Their access to production records, compensation statements, payment statuses, adjustments, financial reports, and exports is determined by the permissions assigned to their role.

### 2.5 Custom Roles and Permissions

Traza must provide a customizable Role-Based Access Control (RBAC) system.

The initial administrative role templates are:

- Supervisor
- Owner
- Accountant

The Operator is not an authenticated administrative application role. Operators are represented through factory-specific records and authenticate only through the production registration interface.

Each factory may create custom administrative roles based on available permissions.

The Owner role must always include all permissions granted to the Supervisor role. The Supervisor role must never inherit Owner-exclusive permissions.

Changes made to a role's permissions must automatically apply to all administrative users assigned to that role within the corresponding factory.

---

## 3. Functional Requirements

| ID | Description | Actor | Priority | Verifiable acceptance criteria |
| :---: | :--- | :---: | :---: | :--- |
| **RF-01** | The system must allow users to register a global administrative account in Traza. | User | High | The system must allow users to create an account by providing the required account information. The system must validate required fields and prevent duplicate account identifiers. Operator records must not require these accounts. |
| **RF-02** | The system must allow authenticated users to create factories within the app. | User | High | Any authenticated user must be able to create a factory and automatically become its Owner. |
| **RF-03** | The system must allow Owners to manage their factories. | Owner | High | Owners must be able to view and update factory information and configuration for factories they own. |
| **RF-04** | The system must support optional Supervisor accounts. | Owner | High | Owners must be able to create and manage Supervisor access within their factories. A factory must remain fully operational without creating a Supervisor account. |
| **RF-05** | The system must enforce the Owner-Supervisor permission hierarchy. | System | High | The Owner must have all permissions available to the Supervisor role, plus Owner-exclusive permissions. Supervisors must be denied access to Owner-exclusive actions. |
| **RF-06** | The system must allow Owners to configure administrative roles and permissions. | Owner | High | Owners must be able to assign roles and permissions to authenticated administrative users within their factories. Permissions must be scoped to the corresponding factory. |
| **RF-07** | The system must allow Owners to create custom administrative roles. | Owner | Medium | Owners must be able to create custom roles based on available permissions. Custom roles must not bypass mandatory system restrictions or Owner-exclusive permissions. |
| **RF-08** | The system must allow Owners to create and manage Operator records. | Owner | High | Owners must be able to create, edit, deactivate, and consult Operator records within their factories. Operator records must not require individual Traza administrative accounts. |
| **RF-09** | The system must automatically generate a unique identification code for each Operator within a factory. | System / Owner | High | The system must automatically generate a unique code for each Operator within the corresponding factory. Owners must be able to modify the generated code. Duplicate codes within the same factory must be rejected. Different factories may use identical codes. |
| **RF-10** | The system must provide a production registration interface suitable for shared use. | Operator | High | The application must provide an interface suitable for a tablet, computer, or other screen implemented by the factory. The interface must allow Operators to identify themselves and register production contributions. |
| **RF-11** | The system must authenticate Operators using their identification code and personal PIN. | Operator / System | High | Operators must provide both their factory-specific identification code and personal four-digit numeric PIN. The system must validate both credentials and confirm that the Operator is active before allowing production registration. |
| **RF-12** | The system must allow Operators to select available production operations. | Operator | High | After successful identification, the production interface must display operations with status OPEN. Only OPEN operations may accept contributions; all other statuses, including CLOSED and CANCELLED, must reject them. Operators must not require prior individual assignment to select an available operation. |
| **RF-13** | The system must allow Operators to register completed production contributions. | Operator | High | Operators must be able to select an OPEN operation, enter the completed quantity, and submit the contribution. Each successful record must be associated with the Operator, Factory, operation, quantity, date, and time. One successful contribution expires the Operator session; a failed submission leaves it active for retry. |
| **RF-14** | The system must validate production contribution quantities. | System | High | The system must reject zero, negative, malformed, or otherwise invalid quantities. Production quantities must use BIGINT storage. Enforce operation quantity limits where applicable and a provisional business maximum of 1,000,000 units per individual contribution. Do not impose an arbitrary factory-wide production quantity limit. Validation must be performed by the backend whenever online. |
| **RF-15** | The system must protect the shared production interface between Operator sessions. | System | High | After the backend confirms one contribution, or when the Factory-configured inactivity timeout elapses, the Operator session must expire and the interface must return to identification. A failed contribution must not expire the session. The next Operator must not access the previous Operator's session or private information. |
| **RF-16** | The system must not require receiver-based contribution verification. | System | High | The standard contribution workflow must not require selecting a Receiver, waiting for Receiver approval, or notifying another Operator before a contribution is registered. |
| **RF-17** | Removed from current scope: discrepancy review and documentation. | — | Out of scope | The current scope includes no discrepancy case, negotiation, or resolution workflow. |
| **RF-18** | Removed from current scope: discrepancy-resolution history workflow. | — | Out of scope | Independent production corrections, compensation adjustments, payment transitions, and other required audit events remain governed by their own requirements. |
| **RF-19** | The system must calculate individual Operator compensation based on recorded production contributions. | System | High | The system must calculate each Operator's compensation independently according to eligible contributions, operation rates, quantities, and applicable factory rules for the selected period. Compensation must not be averaged or distributed equally among Operators by default. |
| **RF-20** | The system must allow factories to configure compensation calculation rules. | Owner / Authorized User | High | Owners or authorized users must be able to configure the parameters used to calculate compensation for production operations. The system must apply the corresponding factory rules and preserve the calculation basis used for generated statements. |
| **RF-21** | The system must calculate individual compensation in Cortes de producción (Production Cuts). | System / Owner | High | For each requested or configured Production Cut period, the system must calculate each Operator's compensation from eligible contributions, applicable operation rates, quantities, and factory rules. Results must be individual, identify the Operator and period, and preserve operations, quantities, rates, amounts, adjustments, and total. A Production Cut is not a labor-payroll calculation. |
| **RF-22** | The system must support independent factory-specific Production Cut and payment cadences. | Owner | High | Each Factory must store an IANA time-zone identifier and independently configurable Production Cut and payment cadence settings. Settings include a frequency unit, interval, and local reference date (anchor); weekly and every-two-week examples use week intervals 1 and 2. Periods are half-open: start inclusive, end exclusive. Each generated CompensationStatement stores its actual start and end instants. Changing settings affects future period calculations only. The Owner may request calculations; automatic scheduled generation is not required. No universal cadence is imposed. |
| **RF-23** | The system must allow Owners to request Corte de producción calculations. | Owner | High | Owners must be able to request individual Production Cut calculations for a selected date range. A requested calculation may be made independently of any configured recurring cadence. |
| **RF-24** | The system must preserve generated compensation statements and their calculation history. | System | High | Generated statements must retain their period, calculation details, adjustments, totals, creation date, and generating user or system process. Changes to compensation rules must not silently modify previously generated statements. Any correction must preserve the original history and identify the responsible user and reason. |
| **RF-25** | The system must support administrative payment tracking and overpayment warnings for Production Cuts. | Owner / Accountant / Authorized User | Medium | Authorized users may transition payments among PENDING, COMPLETED, and CANCELLED; no status is terminal. Every transition requires a reason, responsible user, timestamp, and AuditLog old/new status. A mistakenly completed payment may return to PENDING. `paid_at` is populated only while COMPLETED. Compare the sum of COMPLETED payments with the net compensation (original statement total plus signed adjustments). When recording a payment, changing a status to COMPLETED, or moving a COMPLETED payment to another state, recalculate whether the accumulated COMPLETED amount exceeds net compensation and return/display a warning. PENDING and CANCELLED amounts are excluded. The warning never blocks an operation. Payment records do not transfer money or reserve balances. |
| **RF-26** | The system must allow authorized users to export production and payment information. | Accountant / Authorized User | Medium | Authorized users must be able to export relevant Operator, production, compensation, statement, adjustment, and payment-status information to `.xlsx` format. |
| **RF-27** | The system must allow authorized users to create and manage production orders. | Owner / Supervisor | High | Authorized users must be able to register and consult production orders containing relevant information, including the customer, product, total quantity, and other production details required by the factory. The customer is optional (stored as no value, never as an empty text). Each order receives a Factory-sequential code (`LOT-000001`, `LOT-000002`, ...). Users with `operations.manage` may also create, consult, edit and delete reusable production templates (name unique per Factory ignoring case; contents: reference, product, optional customer, variants, operations and their targets). Selecting a template preloads its configuration into the order-creation form; the user may edit everything and the order is created only on confirmation. The created order is independent of the template and keeps only its provenance; editing a template never changes existing orders. A template that has been used by an order cannot be deleted. Template edits use an optimistic revision number, and creating, editing and deleting a template are audited. An order is limited to 100 operations, 5,000 operation-variant rows and 256 KB of order configuration per request. |
| **RF-28** | The system must allow authorized users to add operations to existing production orders. | Owner / Supervisor | High | Authorized users must be able to add new operations to an existing production order whenever additional manufacturing processes are identified. Adding an operation must not require recreating the production order. Cancelled operations still count toward the order limits of 100 operations and 5,000 operation-variant rows. |
| **RF-29** | The system must support general production operations associated with the entire production order. | Owner / Supervisor | High | Authorized users must be able to register operations that apply to the total quantity of a production order. The system must track the defined quantity and registered contributions for each operation. |
| **RF-30** | The system must support specific production operations associated with a subset of the production order. | Owner / Supervisor | High | Authorized users must be able to register operations that apply only to a specified quantity within a production order. The system must track the defined quantity and registered contributions for each operation. |
| **RF-31** | The system must allow multiple Operators to contribute to the same production operation without individual assignment. | Operator / System | High | Multiple Operators must be able to register contributions against the same available production operation without requiring predefined individual quotas or prior individual assignment. Each contribution must remain individually attributable. |
| **RF-32** | The system must enforce production operation quantity limits. | System | High | Where an operation has a defined production quantity, the system must prevent accepted contributions from exceeding its remaining quantity. Concurrent submissions must not cause the limit to be exceeded. |
| **RF-33** | The system must allow authorized users to correct production contributions. | Owner / Supervisor | High | Operators must not be able to modify submitted contributions. Owners and Supervisors must be able to correct eligible contributions. Each correction must preserve the original value and record the new value, responsible user, date, time, and reason. |
| **RF-34** | The system must allow authorized users to register compensation adjustments. | Owner / Supervisor / Authorized User | High | Authorized users may register signed adjustments independently of discrepancy workflows. Each adjustment preserves the original statement and records amount, reason, responsible user, and timestamp. The original statement total must remain nonnegative. Separately, original total plus all signed adjustments must never be negative; reject an adjustment that would make the net negative. |
| **RF-35** | The system must allow authorized users to cancel, withdraw, or reopen production records. | Owner / Supervisor | Medium | Authorized users must be able to cancel operations that have not started, withdraw or correct eligible contributions, and reopen operations when necessary. Each action must require a reason and preserve the original record and action history. Owner-exclusive actions must remain unavailable to Supervisors. Closing, reopening and cancelling operations and production orders require the `operations.manage` permission. Allowed transitions are OPEN to CLOSED, OPEN to CANCELLED and CLOSED to OPEN; cancellation is final and is refused while ACTIVE contributions exist; an operation is reopened only while its production order is OPEN. |
| **RF-36** | The system must allow authorized users to monitor production orders and operations. | Owner / Supervisor | High | Owners and Supervisors must be able to view production order status, associated operations, registered contributions, completed quantities, remaining quantities, and pending activities according to their permissions. |
| **RF-37** | The system must allow Owners and Supervisors to manually close production orders. | Owner / Supervisor | High | Owners and Supervisors must be able to initiate production order closure. If associated operations remain pending, the system must display a warning before allowing the closure process to continue. |
| **RF-38** | The system must require notes when closing production orders with pending operations. | Owner / Supervisor | High | If a production order contains pending operations, the system must require the user closing the order to provide notes explaining their status before completing the closure. |
| **RF-39** | The system must prevent pending operations from being automatically cancelled when a production order is closed. | System | High | Closing a production order must not automatically cancel its pending operations. Pending operations may remain pending after the production order is closed. Only a user holding `operations.manage` may explicitly close a pending operation, and this action must be recorded with the responsible user, date, time, and reason. |
| **RF-40** | The system must notify authorized users about relevant production and administrative events. | System | Medium | The system must generate notifications for configured events such as production order changes, operational issues, statement generation, and payment-status changes. Notification recipients must follow factory settings and permissions. Discrepancy-case notifications are outside the current scope. |
| **RF-41** | The system must support in-app and push notifications for authenticated administrative users. | System | Medium | Authenticated administrative users must receive in-app notifications and, where supported and permitted, push notifications when the application is in the background or closed. |
| **RF-42** | The system must allow limited offline production contribution registration. | Operator | Medium | When offline registration is available, Operators must be able to register contributions using locally available and previously synchronized factory, Operator, and operation information. The system must clearly identify locally stored contributions as pending synchronization. Operations that require unavailable server-side information or dependencies must require an active connection. |
| **RF-43** | The system must synchronize locally stored production records when connectivity is restored. | System | Medium | The system must synchronize locally stored records when connectivity returns. Each submission must have a stable identifier to prevent duplication; in the current implementation this is `client_request_id`, a UUID chosen by the client and unique per Factory, while the stored contribution keeps its own server-generated `id`. Rejected or conflicting synchronization attempts must be reported without silently discarding local records. |
| **RF-44** | The system must preserve the history of production and administrative changes. | System | High | The system must record relevant changes to Operators, credentials, production orders, operations, contributions, compensation rules, statements, adjustments, payment statuses, roles, and factory configuration. Records must include the responsible user or system process, date, time, action, and reason when applicable. Discrepancy-resolution workflow events are outside current scope. |
| **RF-45** | The system must isolate each factory's operational and administrative information. | System | High | Users must only access records belonging to factories in which they have the required membership and permissions. Backend authorization must enforce this restriction for every relevant request. |
| **RF-46** | The system must securely store Operator PINs. | System | High | Operator PINs must never be stored or exposed as plain text. The system must use a secure password-hashing algorithm suitable for credential storage. Owners must be able to reset a PIN but must not be able to retrieve or view its original value. |
| **RF-47** | The system must allow Owners to manage Operator identification codes and account status. | Owner | High | Owners must be able to modify an Operator's identification code and activate or deactivate the Operator. Deactivated Operators must retain their historical records but must not be allowed to register new contributions. |
| **RF-48** | The system must support multiple administrative sessions across devices. | System / Administrative User | High | An authenticated administrative user must be able to access Traza from multiple devices without a fixed device-count limit. The user must have an option named "Log out of all devices" that terminates all active sessions associated with the account. |
| **RF-49** | The system must expire inactive administrative sessions after 15 days. | System | High | Administrative sessions must expire after 15 consecutive days of inactivity. The system must require authentication again after expiration. |
| **RF-50** | The system must support factory-specific administrative membership. | System | High | A global administrative account must be able to belong to multiple factories. The same user may have different roles and permissions in different factories. Selecting a factory must activate the corresponding factory-scoped permissions. |
| **RF-51** | Removed from current scope: reconciliation of Traza records against independently maintained Operator records. | — | Out of scope | Production Cut calculations use eligible records already maintained in Traza. No external/paper-record reconciliation workflow is included. |
| **RF-52** | The system must allow configurable Production Cut calculation procedures. | Owner | High | Owners can configure factory-specific periods and request calculation for a selected period. Cadence settings describe period boundaries and do not require automatic scheduling. Payment recording remains a manual administrative process. |
| **RF-53** | The system must generate downloadable individual compensation reports in PDF format. | Owner / Accountant / Authorized User | High | Authorized users must be able to generate and download an individual PDF report for an Operator and selected period. The report must include the Operator's production tasks, operation descriptions, applicable operation rates, quantities, dates, relevant notes, compensation amounts, adjustments, and totals. Access must follow factory permissions. |
| **RF-54** | The system must provide a graphical business performance dashboard. | Owner / Authorized User | High | Authorized users must be able to access a graphical dashboard containing relevant factory performance metrics. Available metrics must be based on recorded production and compensation data and must respect the user's permissions. |
| **RF-55** | The system must provide production and compensation analytics. | Owner / Authorized User | High | The system must support analysis of relevant metrics such as production quantities, operation progress, completed and remaining quantities, Operator contributions, compensation totals, adjustments, and historical trends. The availability of each metric must depend on the user's permissions and the information recorded by the factory. |
| **RF-56** | The system must allow Owners to manage the PIN of each Operator. | Owner | High | Owners must be able to assign or reset an Operator's PIN. The system must never display the existing PIN or allow its recovery in plain text. |
| **RF-57** | The system must limit repeated incorrect Operator authentication attempts. | System | High | Five incorrect PIN attempts in any rolling two-minute window must temporarily block authentication for that Operator for 30 minutes. The system must notify the Factory's active Owner account(s) through persistent in-app notifications when the lockout begins. Lockout state must be stored outside the Operator record. The system must not reveal whether an identification code or PIN was the incorrect credential. |
| **RF-58** | The system must preserve Operator historical records after deactivation. | System | High | Deactivating an Operator must prevent new production registrations while preserving historical contributions, corrections, compensation statements, adjustments, and payment records associated with that Operator. |
| **RF-59** | The system must preserve historical production and financial records by default. | System / Owner | High | Production, compensation, adjustment, statement, and payment records must not be automatically deleted on an annual schedule. They must remain available while the factory maintains its account, subject to applicable legal requirements and authorized deletion procedures. |
| **RF-60** | The system must allow Owners to request the deletion of eligible information. | Owner | Medium | Owners must be able to request deletion of eligible factory information. The system must prevent deletion of records that must be retained for operational traceability, accounting, audit, or legal obligations. Deletion procedures must preserve required historical relationships and audit information. |

---

## 4. Non-Functional Requirements

| ID | Description | Category |
| :---: | :--- | :---: |
| **NFR-01** | The system must provide an intuitive interface that allows people with limited technological experience to register production contributions through a shared production interface. | Usability |
| **NFR-02** | The system must protect sensitive information and enforce access restrictions according to each administrative user's permissions and factory membership. | Security |
| **NFR-03** | The system must provide responsive interactions under normal operating conditions. Specific response-time targets must be defined before performance testing. | Performance |
| **NFR-04** | The system must remain available during factory operating hours, according to availability objectives defined for the deployment environment. | Availability |
| **NFR-05** | The system must preserve data integrity and support recovery after unexpected failures. | Reliability |
| **NFR-06** | The system must support an increasing number of factories, devices, Operators, production orders, and production records without requiring a separate application installation for each factory. | Scalability |
| **NFR-07** | The system must follow a maintainable structure that facilitates the modification, testing, and extension of its components. | Maintainability |
| **NFR-08** | The system must support Android and iOS for its initial mobile release. The production interface must support the device form factors selected for deployment. | Compatibility |
| **NFR-09** | The interface must accommodate users with different visual, motor, and cognitive abilities. | Accessibility |
| **NFR-10** | The system must preserve locally registered production records during supported temporary connectivity interruptions and synchronize them when connectivity is restored, without silently losing or duplicating records. | Reliability |
| **NFR-11** | The system must ensure logical data isolation between factories, preventing unauthorized access to information belonging to other factories. | Security |
| **NFR-12** | The system must maintain an auditable history of relevant production, administrative, compensation, and payment operations. | Auditability |
| **NFR-13** | The system must protect data exchanged between production interfaces, administrative applications, and the backend against unauthorized access or modification. | Security |
| **NFR-14** | The system must support data backup and recovery procedures to reduce the risk of permanent information loss. | Reliability |
| **NFR-15** | The system must support different manufacturing workflows and operational practices, allowing each factory to configure its processes without requiring a standardized workflow across all factories. | Flexibility |
| **NFR-16** | The system must incorporate privacy and personal data protection principles into its design and operation, in accordance with applicable regulations. | Privacy |
| **NFR-17** | The production interface must prevent one Operator from accessing another Operator's active session or private information. | Security |
| **NFR-18** | Production contributions must remain traceable to their factory, Operator, operation, timestamp, and originating device or session where available. | Traceability |
| **NFR-19** | Operator PINs and administrative credentials must be stored and processed using appropriate security mechanisms. | Security |
| **NFR-20** | The system must minimize the personal information collected from Operators and restrict its use to legitimate production, compensation, operational, and legal purposes. | Privacy |
| **NFR-21** | The system must preserve the integrity and traceability of corrections, compensation adjustments, and generated statements. | Integrity |
| **NFR-22** | Offline registration must not compromise production quantity limits, data consistency, or the attribution of contributions to Operators. | Reliability |
| **NFR-23** | The system must provide consistent and understandable visual representations of production and financial metrics. | Usability |
| **NFR-24** | The system must ensure that dashboard metrics and financial summaries are calculated from authorized and consistent data sources. | Data Integrity |
| **NFR-25** | The system must retain historical production and financial records by default while the corresponding factory maintains its account, subject to applicable legal obligations and authorized deletion procedures. | Data Retention |

---

## 5. Constraints

| ID | Constraint | Description | Status |
| :---: | :--- | :--- | :---: |
| **CON-01** | Budget | Initial development and testing must prioritize free or low-cost technologies and services. | Confirmed |
| **CON-02** | Initial Deployment | The first functional version must be tested within a single manufacturing company before being offered to other businesses. | Confirmed |
| **CON-03** | Functional Version Deadline | The initial functional version is expected to be ready by January 2027. | Confirmed |
| **CON-04** | Platform Compatibility | The initial mobile application must support both Android and iOS devices. | Confirmed |
| **CON-05** | Multi-Tenant Architecture | Traza must operate as a shared platform where multiple factories can use the same application while keeping their information logically isolated. | Confirmed |
| **CON-06** | Development Environment | Initial backend and database testing may be performed locally, allowing devices connected to the same network to access the application. | Confirmed |
| **CON-07** | Technology Selection | The proposed technology stack includes Flutter, Python/FastAPI, and PostgreSQL. Final technology selection remains subject to validation. | Provisional |
| **CON-08** | Initial Scope | Development must prioritize production registration, production management, Production Cuts for individual compensation, payment tracking, and basic business analytics. Discrepancy and external-record reconciliation workflows are outside current scope. Production Cut periodicity is configured independently by each factory. Payroll and labor-obligation calculations are future, low-priority scope. Independent contribution corrections, compensation adjustments, audit history, and notifications remain in scope under their own requirements. | Confirmed |
| **CON-09** | Commercial Launch | The target date for the initial commercial launch must be confirmed. | Pending |
| **CON-10** | Business Model | Traza is intended to operate under a monthly subscription-based business model, offering different plans with varying features and customization capabilities. | Confirmed |
| **CON-11** | Higher Subscription Plan | The highest subscription plan may offer factory-specific customization according to each customer's operational requirements. The exact scope remains to be defined. | Proposed |
| **CON-12** | Legal Compliance | Traza must account for applicable Colombian personal data protection regulations, including Law 1581 of 2012 and its complementary regulations. | Confirmed |
| **CON-13** | Data Processing Responsibilities | Data processing responsibilities and contractual obligations between Traza and customer factories must be legally established before commercial deployment. | Pending |
| **CON-14** | Human Resources | Initial development and project management will be primarily carried out by a single developer. | Confirmed |
| **CON-15** | Additional Personnel | Additional collaborators may participate in development depending on their availability and willingness to join the project. | Potential |
| **CON-16** | Initial Integration Scope | The initial version will not execute bank transfers or provide direct integrations with external accounting systems. Payment information will be made available through `.xlsx` exports. | Confirmed |
| **CON-17** | Shared Production Device | Each factory is responsible for providing and implementing its own tablet, computer, or screen for production registration. Traza provides the application, not the physical device. | Confirmed |
| **CON-18** | Operator Accounts | Operators do not require individual Traza administrative accounts. Their production identity is represented by a factory-specific identification code and personal PIN. | Confirmed |
| **CON-19** | Optional Supervisor | Supervisor accounts and workflows are optional for each factory. | Confirmed |
| **CON-20** | Operator Data Minimization | Operator records must be limited to identification code, full name, hashed PIN, active/inactive status, and creation date. | Confirmed |
| **CON-21** | Administrative Device Access | Administrative users may access their accounts from multiple devices without a fixed device-count limit. They must be able to terminate all active sessions remotely. | Confirmed |
| **CON-22** | Offline Functionality | Offline contribution registration is supported only when the required information is already available locally and the operation does not depend on unavailable server-side information. | Confirmed |
| **CON-23** | Discrepancy Resolution | Removed from current scope by Product Owner decision. No discrepancy case or negotiation workflow is included; independent contribution corrections and compensation adjustments remain governed by RF-33/RF-34. | Withdrawn |
| **CON-24** | Compensation Reconciliation | Removed from current scope by Product Owner decision. Production Cuts use eligible records already stored in Traza; no external/paper-record reconciliation workflow is included. | Withdrawn |
| **CON-25** | Special Production Events | The initial model does not include a separate special production event workflow. Operators register individual contributions directly against available production operations. | Confirmed |
| **CON-26** | Operator PIN | Operator authentication uses a four-digit numeric PIN combined with a factory-specific identification code. | Confirmed |
| **CON-27** | Operator Authentication Attempts | The system must temporarily block further Operator authentication attempts after five incorrect PIN attempts within a two-minute window. | Confirmed |
| **CON-28** | Administrative Session Expiration | Administrative sessions expire after 15 consecutive days of inactivity. | Confirmed |
| **CON-29** | Administrative Sessions | No fixed maximum number of concurrent administrative devices or sessions will be imposed. | Confirmed |
| **CON-30** | Compensation Adjustments | Compensation corrections are separate signed adjustments that preserve the original calculation and record reason and responsible user. Original statement total is nonnegative, and original total plus signed adjustments must remain nonnegative; reject an adjustment that would make the net negative. | Confirmed |
| **CON-31** | Compensation Reports | Individual compensation reports must be available for download in PDF format. | Confirmed |
| **CON-32** | Historical Data Retention | Production, compensation, adjustment, statement, and payment records must be retained by default while the factory maintains its account. No automatic annual deletion will be implemented. | Confirmed |
| **CON-33** | Historical Data Deletion | Owners may request deletion of eligible information, subject to applicable legal obligations and historical traceability requirements. | Confirmed |
| **CON-34** | Business Dashboard | Authorized users must have access to graphical business performance metrics according to their permissions. | Confirmed |

---

## 6. Legal and Data Protection Considerations

The term Operator is used as neutral product terminology. It does not establish or determine the legal nature of the relationship between a factory and the individuals performing production activities.

The absence of individual Traza administrative accounts and the use of identification codes and PINs do not eliminate potential labor, payroll, social security, tax, or personal data protection obligations.

Traza must incorporate applicable Colombian personal data protection requirements, including Law 1581 of 2012 and its complementary regulations.

Operator information must be limited to the minimum data required for production identification and administration. The initial Operator record must contain only:

- Identification code.
- Full name.
- Hashed PIN.
- Active or inactive status.
- Creation date.

PINs must never be stored as plain text or made available for direct consultation by administrative users.

Production, compensation, and correction records must be protected through appropriate access controls and retention policies. Data minimization must not prevent the preservation of records required for legitimate operational, accounting, or legal purposes.

Historical production and financial records must be retained by default while the factory maintains its account. Deletion or anonymization procedures must consider applicable legal obligations and the need to preserve historical traceability.

Before commercial deployment, the legal responsibilities and contractual obligations between Traza and each customer factory must be established. Appropriate legal advice must be obtained regarding the actual working arrangements and the processing of personal information.
