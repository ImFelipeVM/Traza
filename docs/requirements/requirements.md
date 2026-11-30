# TRAZA Operations Requirements

## 1. Problem Statements

### 1.1 Background

Many manufacturing companies operate under a piece-rate payment system, in which employees are compensated according to the number of tasks or production operations they successfully complete.

This system can encourage productivity and provide a more direct relationship between individual performance and compensation. However, managing these operations using traditional paper-based methods creates significant administrative challenges.

Companies often rely on supervisors or designated personnel to manually record, monitor, and verify employees' daily activities. This process becomes increasingly difficult as production volume and workforce size grow.

### 1.2 The Problem

Traditional task-tracking methods present several limitations:

- **Lack of traceability:** It can be difficult to determine who performed a specific operation, when it was completed, and who verified it.
- **Administrative workload:** Supervisors must spend considerable time recording and checking production activities instead of focusing on other operational responsibilities.
- **Calculation errors:** Manually consolidating completed tasks and calculating individual employee earnings increases the risk of human error.
- **Limited transparency:** Employees and management may have difficulties accessing reliable information about completed, pending, or verified tasks.
- **Information fragmentation:** Production records and accounting information may be stored in separate systems, making reconciliation and financial reporting more complicated.

These limitations can affect operational efficiency, information reliability, and trust in the payment process.

### 1.3 Proposed Solution

Traza is a digital task management and production traceability system designed to streamline the registration, verification, and monitoring of manufacturing operations.

The system introduces a collaborative verification process in which employees participate directly in validating production activities.

When an employee completes an operation, they register their contribution in Traza. The person responsible for receiving the completed work can then verify whether the operation was properly performed. This creates a record of both the person who completed the contribution and the person who verified it.

Production activities may be organized into production orders and operations. Employees may collaborate on the same operation, and special production events can be registered when employees participate without receiving individual task assignments beforehand.

By centralizing this information, Traza aims to provide a reliable record of production activities, reduce manual administrative work, and facilitate the calculation of individual employee compensation.

The system will initially support the export of production and payment-related information in `.xlsx` format for subsequent use in the company's accounting processes. Direct integration with accounting software is not part of the initial scope.

### 1.4 The Project Vision

Traza aims to become a reliable digital platform for managing production operations in manufacturing environments, improving transparency, accountability, and efficiency while reducing dependence on manual record-keeping.

### 1.5 Dispute Resolution and Business Configurability

Traza recognizes that disagreements may arise during the verification process when the receiving person considers that a completed operation does not meet the expected quality standards.

Manufacturing companies may have different organizational structures, operational policies, and approaches to task verification. Therefore, the system aims to provide a configurable environment that adapts to each company's specific requirements. These configurations may allow the Owner to assign different individuals or roles to handle operational issues and disputes.

During factory creation and initial setup, the Owner will be responsible for defining the operational rules and assigning the appropriate responsibilities to authorized personnel. Certain rules, such as mandatory Supervisor intervention after a rejected contribution, will remain standard system rules and will not be configurable.

## 2. Target Users

Traza is designed for manufacturing companies that require a centralized system to manage production operations, employee activities, task verification, and payment-related information.

Company Owners will be able to customize the permissions associated with each role and assign those roles to individual users according to the company's organizational structure. The predefined templates are intended to simplify initial configuration while preserving flexibility for different manufacturing environments.

The system identifies four initial user templates:

### 2.1 Employee

Employees interact with the system to receive assigned tasks, register completed production contributions, and consult relevant information about their activities. Employees who have the corresponding permissions may also verify work performed by other employees.

### 2.2 Supervisor

Supervisors are responsible for overseeing production activities and managing operational processes according to the permissions assigned by the company Owner. They must intervene when a production contribution is rejected by a Receiver.

### 2.3 Owner

The Owner has administrative control over the company's environment within Traza. This includes managing the factory profile, configuring operational policies, creating roles, assigning permissions, and overseeing production activities.

### 2.4 Accountant

Accountants interact with an interface focused on the company's financial and payment-related information. Their access to production and financial records is determined by the permissions assigned to their role.

### 2.5 Custom Roles and Permissions

Traza aims to provide a customizable Role-Based Access Control (RBAC) system.

Each company will be able to create custom roles based on predefined role templates:

- Employee
- Supervisor
- Owner
- Accountant

Changes made to a role's permissions will automatically apply to all users assigned to that role within the factory. Companies can create additional custom roles when specific users require different permission configurations.

## 3. Functional Requirements

| ID | Description | Actor | Priority | Verifiable acceptance criteria |
| :---: | :--- | :---: | :---: | :--- |
| **RF-01** | The system must allow users to register a global account in the Traza app. | User | High | The system must allow users to create an account by providing their username, first name, last name, email address, phone number, and country. The system must reject registration when required information is missing, the email address is already registered, or the submitted information does not meet the applicable validation rules. |
| **RF-02** | The system must allow factory Owners to invite users to join their factories. | Owner | High | Owners must be able to invite users directly or generate invitation links. Invited users must be able to accept or reject invitations. A user must become a factory member only after accepting a valid invitation. The user who creates a factory must automatically become its Owner. |
| **RF-04** | The system must notify Owners when an invitation to their factory is rejected. | System | Low | Owners must receive a notification whenever an invited user rejects their invitation. |
| **RF-05** | The system must allow Owners to configure factory roles and their permissions. | Owner | High | Owners must be able to create custom roles based on the predefined Employee, Supervisor, Owner, and Accountant role templates. The system must support a Role-Based Access Control (RBAC) model in which permissions are scoped to the corresponding factory. |
| **RF-06** | The system must allow Owners to assign one role to each factory member. | Owner | Medium | Owners must be able to manage factory members and assign one role to each member within that factory. The same user may have different roles in different factories. |
| **RF-07** | The system must allow Owners to configure permissions for existing roles. | Owner | Medium | Owners must be able to modify the permissions associated with existing roles. Changes must automatically apply to all users assigned to the modified role within that factory. |
| **RF-08** | The system must allow employees to register assigned production tasks or operations as completed. | Employee | High | Employees must be able to mark an assigned task or operation as completed, record the quantity they processed, and designate the person responsible for receiving and verifying their contribution. The designated Receiver must be notified of the pending verification. |
| **RF-09** | The system must allow designated Receivers to verify completed production contributions. | Receiver / Authorized User | High | The designated Receiver must be able to approve or reject a contribution according to the factory's established quality standards. The system must record the verification result, the responsible person, and the date and time of verification. |
| **RF-10** | The system must allow registered users to create factories within the app. | User | High | Any registered user must be able to create a factory and automatically become its Owner. |
| **RF-11** | The system must allow Owners to configure operational workflows according to their factory's policies. | Owner | Medium | Owners must be able to designate the individuals or roles responsible for handling operational issues and define the responsibilities associated with those workflows. |
| **RF-12** | The system must allow Owners to configure how operational issues and disputes are handled within their factories. | Owner | Medium | Owners must be able to define workflows for common operational issues and disputes, including responsible individuals or roles and the actions required to resolve each issue. These configurations must not override mandatory system rules, such as Supervisor intervention after a rejected contribution. |
| **RF-13** | The system must notify the Supervisor when a production contribution is rejected. | System | High | Whenever a Receiver rejects a contribution, the system must notify the Supervisor. This notification must be sent regardless of the factory's other notification preferences. |
| **RF-14** | The system must notify employees when their production contributions are approved or rejected. | System | Medium | Whenever a Receiver approves or rejects an employee's contribution, the system must notify the employee who registered it. |
| **RF-15** | The system must calculate employee compensation based on verified production contributions within a defined period. | System | High | The system must calculate each employee's compensation according to the applicable factory rules and the verified production contributions recorded during the selected period. Contributions that have not been approved must not be treated as verified contributions for the calculation. |
| **RF-16** | The system must allow each factory to configure its compensation calculation rules. | Owner / Authorized User | High | The Owner or an authorized user must be able to configure the parameters used to calculate employee compensation according to the factory's production and payment policies. |
| **RF-17** | The system must allow authorized users to document and resolve disputes related to production activities. | Owner / Supervisor / Authorized User | Medium | Authorized users must be able to record the incident, its consequences, the resolution decision, corrective actions, relevant notes, and the person responsible for resolving the dispute. They must be able to mark the dispute as resolved. The Owner must be able to intervene in a dispute and override a previous decision when authorized. The system must preserve the dispute history for future operational and compensation assessments. |
| **RF-18** | The system must allow authorized users to track employee payment statuses. | Owner / Accountant | Medium | Authorized users must be able to view employee compensation records and mark each payment as either Pending or Completed. The system must store the payment status without executing bank transfers. |
| **RF-19** | The system must allow authorized users to export employee production and payment information to an accounting-compatible format. | Accountant / Authorized User | Medium | The system must allow authorized users to generate an `.xlsx` file containing relevant employee production, compensation, and payment information for subsequent registration or processing in the factory's accounting system. |
| **RF-20** | The system must allow Owners to cancel, reopen, or revoke production tasks when operational corrections or irregularities are identified. | Owner | Medium | Owners must be able to cancel tasks that have not yet been performed, withdraw tasks marked as completed, or reopen verified tasks when necessary. Each action must require a reason. The system must preserve the original records and register who performed the action, when it occurred, and why. |
| **RF-21** | The system must restrict employees' access to production tasks according to their assigned permissions. | System | High | By default, employees must only be able to view their own tasks and complete task history. Access to other employees' tasks must be denied unless an authorized Owner explicitly grants the corresponding permission. A designated Receiver must be able to access the contribution assigned for verification. Employees must be able to view the verification details of their own contributions. |
| **RF-22** | The system must allow users to belong to multiple factories using a single global account. | System | High | A registered user must be able to belong to multiple factories through accepted invitations or factory creation. The user must be able to have a different role and set of permissions in each factory. |
| **RF-23** | The system must allow users to switch between their associated factories without signing out. | User | High | Users who belong to multiple factories must be able to select and switch between them through an in-app factory selector. |
| **RF-24** | The system must isolate each factory's operational and administrative information. | System | High | Users must only be able to access factory records for which they have the corresponding membership and permissions. Requests to access records belonging to another factory without authorization must be denied. |
| **RF-25** | The system must allow authorized users to create and manage production orders. | Owner / Supervisor | High | Authorized users must be able to register and consult production orders containing relevant information, including the customer or client, the total garment quantity, and other production details required by the factory. |
| **RF-26** | The system must allow authorized users to add production operations to existing production orders according to changing production needs. | Owner / Supervisor | High | Authorized users must be able to add new operations to an existing production order whenever additional or previously overlooked manufacturing processes are identified. Adding an operation must not require recreating the production order. |
| **RF-27** | The system must support general production operations associated with the entire production order. | Owner / Supervisor | High | Authorized users must be able to register operations that apply to the total quantity of garments in a production order. The system must prevent the sum of registered employee contributions for an operation from exceeding the quantity defined for that operation. |
| **RF-28** | The system must support specific production operations associated with a subset of the production order. | Owner / Supervisor | High | Authorized users must be able to register operations that apply only to a specified quantity of garments within a production order. The system must prevent the sum of registered employee contributions for an operation from exceeding the quantity defined for that operation. |
| **RF-29** | The system must allow multiple employees to contribute to the same production operation. | Owner / Supervisor / Employee | High | The system must allow multiple employees to participate in the same operation without requiring a fixed individual production quota. Each employee must be able to register their own contribution and completed quantity. |
| **RF-30** | The system must allow authorized users to register special production events involving employees who collaborated without prior individual task assignments. | Owner / Supervisor | High | Owners and Supervisors must be able to register a special production event after the extraordinary production activity has taken place or after the associated dispatch. The event must identify the participating employees and the production order to which it belongs. |
| **RF-31** | The system must allow authorized users to record the operations and total production quantity associated with special production events. | Owner / Supervisor | High | Authorized users must be able to register the operation performed and the total quantity processed during a special event. The event must preserve its relationship with the corresponding production order and identify its participants. |
| **RF-32** | The system must allow each factory to configure how contributions are distributed among participants in special production events. | Owner | High | Owners must be able to configure the contribution distribution method used for special events. The system must support an equal-share distribution method in which the total quantity is divided among the registered participants. The selected method must be applied consistently within the corresponding factory. |
| **RF-33** | The system must submit special production event contributions to the regular verification process. | System / Receiver | High | Contributions generated from special events must follow the same verification process as regular production contributions. The Receiver must be able to approve or reject them, and the system must preserve their verification history and relationship with the production order. |
| **RF-34** | The system must require Supervisor intervention when a production contribution is rejected. | Supervisor | High | After a Receiver rejects a contribution, the Supervisor must review the situation and determine the next procedure, such as correction, re-execution, or another operational measure. Employees must not be able to resubmit the contribution directly without this intervention. The Supervisor's decision and any subsequent actions must be recorded. |
| **RF-35** | The system must allow authorized users to monitor production orders and their associated operations. | Owner / Supervisor | High | Owners and Supervisors must be able to view the status of production orders, their operations, registered contributions, verification results, and pending activities according to their permissions. |
| **RF-36** | The system must allow Owners and Supervisors to manually close production orders. | Owner / Supervisor | High | Owners and Supervisors must be able to initiate the closure of a production order. If associated operations remain pending, the system must display a warning before allowing the closure process to continue. |
| **RF-37** | The system must require notes when closing production orders with pending operations. | Owner / Supervisor | High | If a production order contains pending operations, the system must require the user closing the order to provide notes explaining the status of those operations before completing the closure. |
| **RF-38** | The system must prevent pending production operations from being automatically cancelled when a production order is closed. | System | High | Closing a production order must not automatically cancel its pending operations. Pending operations may remain pending after the production order is closed. Only the Owner may explicitly close a pending operation, and this action must be recorded separately with its responsible user, date, time, and reason. |
| **RF-39** | The system must notify users about relevant production and administrative events. | System | Medium | The system must generate notifications for relevant events, including pending verifications, approved or rejected contributions, operational issues, and dispute resolution. Notification recipients must follow the factory's configured responsibilities, except for mandatory notifications such as rejection alerts to the Supervisor and verification results to the employee who registered the contribution. |
| **RF-40** | The system must support in-app and push notifications. | System | Medium | Users must receive in-app notifications while using Traza and push notifications when the application is running in the background or closed, provided the device supports them and notification permissions are enabled. |
| **RF-41** | The system must allow employees to register production contributions without an active internet connection. | Employee | High | Employees must be able to register production contributions while offline. The records must be stored locally until an internet connection becomes available. The application must clearly indicate that offline records have not yet been confirmed by the server. |
| **RF-42** | The system must synchronize locally stored production records when internet connectivity is restored. | System | High | The system must attempt to synchronize locally stored records when connectivity returns. A contribution must not be considered officially registered or completed until the server validates and confirms it. Rejected or conflicting synchronization attempts must be reported to the user without silently discarding the local record. |
| **RF-43** | The system must preserve the history of production and administrative changes. | System | High | The system must record relevant changes to production tasks, contributions, verifications, disputes, production orders, and payment statuses, including the responsible user, date, time, and reason when applicable. Historical records must remain available to authorized users. |

## 4. Non-Functional Requirements

| ID | Description | Category |
| :---: | :--- | :---: |
| **NFR-01** | The system must provide an intuitive, mobile-first interface based on Human-Centered Design principles, allowing users with limited technological experience to operate the application. | Usability |
| **NFR-02** | The system must protect sensitive information and enforce access restrictions according to each user's permissions and factory membership. | Security |
| **NFR-03** | The system must provide responsive interactions under normal operating conditions. Specific response-time targets must be defined before performance testing. | Performance |
| **NFR-04** | The system must remain available during factory operating hours, according to availability objectives defined for the deployment environment. Specific availability targets must be established before commercial deployment. | Availability |
| **NFR-05** | The system must preserve data integrity and support recovery after unexpected failures. | Reliability |
| **NFR-06** | The system must support an increasing number of factories, users, production orders, and production records without requiring a separate application installation for each factory. | Scalability |
| **NFR-07** | The system must follow a maintainable structure that facilitates the modification, testing, and extension of its components. | Maintainability |
| **NFR-08** | The system must support Android and iOS for its initial mobile release. | Compatibility |
| **NFR-09** | The interface must accommodate users with different visual, motor, and cognitive abilities. | Accessibility |
| **NFR-10** | The system must preserve locally registered production records during temporary connectivity interruptions and synchronize them when connectivity is restored, without silently losing or duplicating records. | Reliability |
| **NFR-11** | The system must ensure logical data isolation between factories, preventing unauthorized access to information belonging to other factories. | Security |
| **NFR-12** | The system must maintain an auditable history of relevant production, verification, compensation, and administrative operations. | Auditability |
| **NFR-13** | The system must protect data exchanged between the mobile application and the backend against unauthorized access or modification. | Security |
| **NFR-14** | The system must support data backup and recovery procedures to reduce the risk of permanent information loss. | Reliability |
| **NFR-15** | The system must support different manufacturing workflows and operational practices, allowing each factory to configure its processes without requiring a standardized workflow across all factories. | Flexibility |
| **NFR-16** | The system must incorporate privacy and personal data protection principles into its design and operation, in accordance with applicable regulations. | Privacy |

## 5. Constraints

| ID | Constraint | Description | Status |
| :---: | :--- | :--- | :---: |
| **CON-01** | Budget | Initial development and testing must prioritize free or low-cost technologies and services. | Confirmed |
| **CON-02** | Initial Deployment | The first functional version must be tested within a single manufacturing company before being offered to other businesses. | Confirmed |
| **CON-03** | Functional Version Deadline | The initial functional version is expected to be ready by January 2027. | Confirmed |
| **CON-04** | Platform Compatibility | The initial mobile application must support both Android and iOS devices. | Confirmed |
| **CON-05** | Multi-Tenant Architecture | Traza must operate as a shared platform where multiple factories can use the same application while keeping their information logically isolated. | Confirmed |
| **CON-06** | Development Environment | Initial backend and database testing may be performed locally, allowing mobile devices connected to the same network to access the application. | Confirmed |
| **CON-07** | Technology Selection | The proposed technology stack includes Flutter, Python/FastAPI, and PostgreSQL. Final technology selection remains subject to validation. | Provisional |
| **CON-08** | Initial Scope | Development should prioritize the core production, verification, and compensation workflows before introducing secondary functionality. | Proposed |
| **CON-09** | Commercial Launch | The target date for the initial commercial launch must be confirmed. The previously stated date of March 2026 must be reviewed because it precedes the current project timeline. | Pending |
| **CON-10** | Business Model | Traza will operate under a monthly subscription-based business model, offering different membership plans with varying features and customization capabilities. | Confirmed |
| **CON-11** | Higher Subscription Plan | The highest subscription plan is intended to offer company-specific customization according to each customer's operational requirements. The exact scope of this customization remains to be defined. | Proposed |
| **CON-12** | Legal Compliance | Traza must comply with applicable Colombian personal data protection regulations, including Law 1581 of 2012 and its complementary regulations. | Confirmed |
| **CON-13** | Data Processing Responsibilities | Data processing responsibilities and contractual obligations between Traza and its customer factories must be legally established before commercial deployment. | Pending |
| **CON-14** | Human Resources | Initial development and project management will be primarily carried out by a single developer. | Confirmed |
| **CON-15** | Additional Personnel | Additional collaborators may participate in development depending on their availability and willingness to join the project. | Potential |
| **CON-16** | Initial Integration Scope | The initial version will not execute bank transfers or provide direct integrations with external accounting systems. Payment information will be made available through `.xlsx` exports. | Confirmed |
