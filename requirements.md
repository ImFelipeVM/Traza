# TRAZA Operations Requirements:

## 1. Problem Statements: 

### 1.1 BackGround

Many manufacturing companies operate under a piece-rate payment system, in which employees are compensated according to the number of tasks or production operations they successfully complete.

This system can encourage productivity and provide a more direct relationship between individual performance and compensation. However, managing these operations using traditional paper-based methods creates significant administrative challenges.

Companies often rely on supervisors or designated personnel to manually record, monitor, and verify employees' daily activities. This process becomes increasingly difficult as production volume and workforce size grow.

### 1.2 The Problem

Traditional task-tracking methods present several limitations:

Lack of traceability: It can be difficult to determine who performed a specific operation, when it was completed, and who verified it.

Administrative workload: Supervisors must spend considerable time recording and checking production activities instead of focusing on other operational responsibilities.

Calculation errors: Manually consolidating completed tasks and calculating individual employee earnings increases the risk of human error.

Limited transparency: Employees and management may have difficulties accessing reliable information about completed, pending, or verified tasks.

Information fragmentation: Production records and accounting information may be stored in separate systems, making reconciliation and financial reporting more complicated.

These limitations can affect operational efficiency, information reliability, and trust in the payment process.

### 1.3 Proposed Solution

Traza is a digital task management and production traceability system designed to streamline the registration, verification, and monitoring of manufacturing operations.

The system introduces a collaborative verification process in which employees participate directly in validating production activities.

When an employee completes an operation, they register the task in Traza. The employee responsible for receiving the completed work can then verify that the operation was properly performed. This creates a record of both the person who completed the task and the person who verified it.

Once a product or production batch is completed, the company owner or authorized management personnel can review the recorded operations and validate the overall production process.

By centralizing this information, Traza aims to provide a reliable record of production activities, reduce manual administrative work, and facilitate the calculation of individual employee earnings.

Additionally, the system is intended to support integration with existing accounting software, allowing production records and payment-related information to become part of a more connected administrative workflow.

### 1.4 The Project Vision

Traza aims to become a reliable digital platform for managing production operations in manufacturing environments, improving transparency, accountability, and efficiency while reducing dependence on manual record-keeping.

### 1.5 Dispute Resolution and Business Configurability

Traza recognizes that disagreements may arise during the verification proccess when the receiving employee doesn't consideer that the completed operation does not meet the expected quality standarts.

In such cases, Traza recognizes that manufacturing companies may have different organizational structures, operational policies, and approaches to task verification. Therefore, the system aims to provide a configurable environment that adapts to each company's specific requirements. These configuration may allow the owner to asign different individuals or roles for handling disagreements during the task verification proccess. 

During the factory creation and initial setup process, the company owner will be responsible for defining the operational rules and assigning the appropriate responsibilities to authorized personnel.

## 2. Target Users

Traza is designed for manufacturing companies that require a centralized system to manage production operations, employee activities, task verification, and payment-related information.

Company owners will be able to customize the permissions associated with each role and assign those roles to individual users according to the company's organizational structure. The predefined templates are intended to simplify initial configuration while preserving flexibility for different manufacturing environments.

The system identifies four initial user templates:

### 2.1 Employee

Employees interact with the system to register completed operations, receive assigned tasks, verify work performed by other employees, and consult relevant information about their activities.

### 2.2 Supervisor

Supervisors are responsible for overseeing production activities and managing operational processes according to the permissions assigned by the company owner.

### 2.3 Owner

The owner has administrative control over the company's environment within Traza. This includes managing the factory profile, configuring operational policies, creating roles, assigning permissions, and overseeing production activities.

### 2.4 Accountant

Accountants interact with a dedicated interface focused on the company's financial and payment-related information. Their access to production and financial records is determined by the permissions assigned to their role.

### 2.5 Custom Roles and Permissions

Traza aims to provide a customizable Role-Based Access Control (RBAC) system.

Each company will be able to create custom roles based on predefined permission templates:

- Employee
- Supervisor
- Owner
- Accountant

Changes made to a role's permissions will automatically apply to all users assigned to that role. Companies can create additional custom roles when specific users require different permission configurations.

## 3. Functional Requirements

| ID | Description | Actor | Priority | Verifiable acceptance criteria |
| :---: | :--- | :---: | :---: | :--- |
| **RF-01** | The system must allow register users in the Traza APP. | Users | High | It allows register each user taking their data: Username, First Name, Last Name, E-Mail, Phone Number and Country.|
| **RF-02** | The system must allow factory owners to invite employees to join their factory in Traza. | Owner | High | The Owners must invite employees to the factory. |
| **RF-03** | The system must allow users to request membership in a factory. | Employees | Medium | The Owners must be allowed to receive join requests from employees to the factory. |
| **RF-04** | The system must notify to Owners when someone refuses the invitation to the Factory. | System | Low | The Owners must receive a notification when an employee refuses to join to the factory when they receive the invite. |
| **RF-05** | The system must allow Owners to configurate the roles that the Factoy needs.| Owner | High |The Owner must be able to create a role with their permisions, based in the Employee, Supervisor, Counter and Owner in order to create a RBAC system.|
| **RF-06** | The system must allow Owners to configurate a single role to each employee. | Owner | Medium | Owners are going to have a section inside the App where they can gest each employee and configurate their specific role. |
| **RF-07** | The system must allow Owners to configurate the permissions for the existing roles. | Owner | Medium | Owners must be able to modify the permissions of existing roles. Changes must automatically apply to all users assigned to the modified role. |
| **RF-08** | The system must allow to each employee to register a Task as 'Done', pending to be confirmed.| Employee | High | The system must allow employees to mark their assigned tasks as completed and designate the employee responsible for receiving and verifying the completed operation. The designated receiver must be notified of the pending verification. Authorized users must also be able to act as receivers when the production process involves external parties that do not use Traza.|
| **RF-09** | The system must allow designated receiving employees to verify completed tasks. | Employee / Authorized Receiver | High | The designated receiver must be able to confirm whether a completed task meets the company's established quality standards. The system must record the verification result and notify the task creator. |
| **RF-10** | The system must allow Users to create a factory inside the app. | User | High | When an User is registered, Traza must allow the User to create its own factory.|
| **RF-11** | The system must allow Owners to configure operational workflows according to their company's policies. | Owner | Medium | The Owner must be able to configure the individuals or roles responsible for handling operational issues and disputes within the factory. |
| **RF-12** | The system must allow the Owner of the factory to edit the permissions of the factory. | Owner | Low | When the Owner create the factory, the interface must have a very specific permissions and potential issues interface where the Owner can stablish a workflow for most general issues and bottlenecks of his company. |
| **RF-13** | The system must notify the Owner or Supervisor when a task is rejected.| System | Low | Whenever it occurs a dispute, the system must notify to a person of the specific role that the owner configured in order to solve the issue that the company is presenting and get things back to the normal workstate. |
| **RF-14** | The system must notify the task creator when a task is approved.| System | Low | The Owner must receive a notification when a Task is marked as Done in order to check that everything is working as expected. |
| **RF-15** | The system must calculate each salary according to the tasks done by each employee in a defined time-lapse. | System | High | The Owner's interface must have a section where the system calculates the salary of each employee and the Owner can mark each payment as 'Done' or as 'Pending'. |
| **RF-16** | The system must allow each factory to configure its compensation calculation rules.. | System | High | The Owner must be able to configure the parameters used to calculate employee compensation according to the company's production and payment policies. |
| **RF-17** | The system must allow authorized users to document and resolve disputes related to completed tasks. | Owner / Supervisor | Medium | Authorized users must be able to record the resolution decision and add notes describing the incident, its consequences, and any corrective actions taken. These records must remain accessible for future compensation assessments. |
| **RF-18** | The system must receive a confirmation when a dispute is solved with its respective note. | Owner/Supervisor | Medium | The authorized user must be able to mark a dispute as 'Solved' and provide a resolution note describing the decision and any corrective actions taken. The resolution record must be stored and made available for future compensation assessments. |
| **RF-19** | The system must link the employees payments to an accounting system. | System | Low | The system will create an .xlsx file where the counter can notify the Owner to determine the payment of each employee and register it to the Company's countability system.|
| **RF-20** | The system must allow Owners to cancel, reopen, or revoke tasks when operational corrections or irregularities are identified. | Owner | Medium | The Owner must be able to reverse a task's current status and provide a mandatory reason for the action. The system must preserve the original task records, register the person responsible for the change, and make the information available for future operational and compensation assessments. |