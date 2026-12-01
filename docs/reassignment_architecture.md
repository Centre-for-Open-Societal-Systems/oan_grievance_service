# Governed Grievance Reassignment Architecture

## 1. Executive Summary & Context

In a multi-department public grievance redressal ecosystem, reassigning cases between staff officers or across distinct administrative departments represents a critical control boundary. Historically, informal workflows allow "ticket dumping" across departmental walls without mutual consent, or permit officers to arbitrarily reassign cases without supervision.

This architecture establishes a **Governed Reassignment Protocol** founded on three core tenets:

1. **Receiving Desk Authority:** A case cannot be transferred without the consent of the **receiving desk** (the target department and category). The request goes to the officer one rung above the requester on that desk, so an L1 officer's request reaches that desk's L2 officer. It is never decided by the officer who raised it.
2. **Desk-Level Configurable Autonomy:** Approval requirements are managed dynamically at the service desk level. Administrative units can operate in autonomous direct-handoff mode or in supervised-approval mode based on operational maturity.
3. **Coordinated Scope & SLA Realignment:** Reassignment is not merely a label change. It aligns the grievance's service classification, specific grievance sub-type, operational desk, and SLA timeline to the target department's operational mandate.

---

## 2. High-Level System Architecture & Domain Model

```mermaid
flowchart TD
    subgraph ClientLayer["Interaction Layer"]
        StaffAPI["Staff API & Portal"]
        AdminDesk["Administrative Operations"]
    end

    subgraph GovernanceLayer["Governance & Request Engine"]
        ReassignmentEngine["Reassignment Resolution Engine"]
        ChangeRequestRecord["Change Request Governance Record"]
        StalenessValidator["Concurrency & Staleness Validator"]
    end

    subgraph DomainEntities["Core Domain Entities"]
        GrievanceCase["Grievance Case"]
        RBACDesk["RBAC Service Desk"]
        SLAPolicy["SLA & Timeline Policy"]
    end

    subgraph ResolutionLayer["Execution & Side Effects"]
        CaseUpdater["Atomic Case State Update"]
        SLAReset["SLA Clock Realignment"]
        Notifier["Notification & Audit Pipeline"]
    end

    ClientLayer --> ReassignmentEngine
    ReassignmentEngine --> RBACDesk
    ReassignmentEngine --> ChangeRequestRecord
    ChangeRequestRecord --> StalenessValidator
    StalenessValidator --> CaseUpdater
    CaseUpdater --> GrievanceCase
    CaseUpdater --> SLAReset
    SLAReset --> SLAPolicy
    CaseUpdater --> Notifier
```

### Core Domain Entities

- **Grievance Case:** The central record tracking citizen submissions, geographical jurisdiction, classification (category and grievance type), current assignment (assigned department and officer), workflow state, and SLA timeline.
- **RBAC Service Desk:** The organizational work unit defining jurisdiction (geographic area and department), accepted subject scope (category and grievance type filters), assigned officer ranks, and operational policies.
- **Change Request Governance Record:** An immutable audit and staging document capturing proposed field modifications, snapshotted initial values, routing metadata, approval status, and justification trails.
- **SLA Configuration:** Defines expected resolution timeframes, escalation milestones, working calendar schedules, and clock management behaviors.

---

## 3. Core Governance & Reassignment Rules

```mermaid
flowchart TD
    Start["Initiate Reassignment Request"] --> CheckActor{"Is Requesting Actor an Unrestricted Admin?"}

    CheckActor -- Yes --> ImmediateApprove["Auto-Approve Immediately (Apply Changes)"]
    CheckActor -- No --> CheckDeskFlag{"Does Source Desk Require Approval?"}

    CheckDeskFlag -- No (Flag OFF) --> ImmediateApprove
    CheckDeskFlag -- Yes (Flag ON) --> CheckTargetDept{"Is Move Within Same Department or Cross-Department?"}

    CheckTargetDept -- "Within Same Dept" --> CheckDeptHead{"Is Requester the Category Admin?"}
    CheckDeptHead -- Yes --> ImmediateApprove
    CheckDeptHead -- No --> RouteOwnHead["Route to Source Category Admin"]

    CheckTargetDept -- "Cross-Department" --> CheckTargetHead{"Is Requester the Target Category Admin?"}
    CheckTargetHead -- Yes --> ImmediateApprove
    CheckTargetHead -- No --> RouteTargetHead["Route to Target Category Admin"]

    RouteOwnHead --> PendingQueue["Staged in Pending Queue"]
    RouteTargetHead --> PendingQueue
```

### 1. The Receiving Desk's Senior

- A reassignment request is routed to the officer one rung above the requester on the **receiving** desk (the target department and category). A rung nobody holds there is skipped; if nobody above the requester holds the desk, the request waits in the admin queue.
- The head of the target department may decide it directly when they raise it themselves, and an unrestricted administrator may always decide it.
- A deferral is different: it goes to the requester's own supervisor.

### 2. Desk-Level Configurable Autonomy

- Approval enforcement is configured on the **source RBAC desk** (`reassignment_requires_approval`).
- **Flag OFF:** Any officer on that desk can reassign cases directly, including across departmental lines. The transfer applies immediately upon submission while retaining full audit tracking and notification dispatch.
- **Flag ON (Default Safe Setting):** Reassignment requests must follow the formal approval route and be decided by the receiving desk's senior or an unrestricted administrator.

### 3. Actor Authority & Role Levels

- **Unrestricted Administrators:** Bypass approval constraints, acting directly on any department and case.
- **Category Admin (`department_head` rung):** Evaluated dynamically as the officer holding the top active leadership rank covering the target department and the grievance's administrative jurisdiction.
- **Self-Approval Prohibition:** A requester can never approve their own pending change request, ensuring separation of duties.

---

## 4. Dynamic Scope Alignment (Category & Type Resolution)

When transferring a grievance to a new department or officer, the case must conform to what the receiving desk is chartered to handle.

```mermaid
flowchart TD
    ReceivingDesks["Identify Candidate Receiving Desks"] --> CategoryCheck{"Does any receiving desk accept the current category?"}

    CategoryCheck -- Yes --> KeepCategory["Retain Current Category"]
    CategoryCheck -- No --> DistinctCats{"How many distinct categories do receiving desks cover?"}

    DistinctCats -- "Exactly One" --> AutoSelectCat["Automatically Adapt to That Category"]
    DistinctCats -- "Multiple" --> ExplicitChoiceRequired["Reject: Caller Must Specify Target Category"]

    KeepCategory --> TypeCheck
    AutoSelectCat --> TypeCheck

    TypeCheck{"Does current type match target category?"} -- Yes --> CheckDeskType{"Is desk restricted to specific grievance type?"}
    TypeCheck -- No --> CheckTypeOptions{"Available active types under category?"}

    CheckDeskType -- "Desk has specific type" --> AutoSelectType["Assign Desk-Mandated Grievance Type"]
    CheckDeskType -- "Desk accepts all" --> KeepType["Retain Current Type"]

    CheckTypeOptions -- "Single Active Type" --> AutoSelectSingleType["Auto-Select Only Available Type"]
    CheckTypeOptions -- "Multiple Types" --> ExplicitTypeRequired["Reject: Caller Must Specify Target Type"]
```

1. **Category Inheritance:**

   - If any candidate desk in the target department handles the case's current category, the category is preserved.
   - If candidate desks handle exactly one alternative category, the grievance automatically transitions to that category.
   - If candidate desks handle multiple alternative categories, the system refuses automatic guessing and demands an explicit target category selection.

2. **Grievance Type Inheritance:**

   - If receiving desks enforce a specific grievance sub-type, that type is applied.
   - If the current grievance sub-type remains valid under the resolved category, it is preserved.
   - If the category changes and multiple active sub-types exist, the caller must specify the target type.

3. **Officer Selection:**
   - If a specific target officer is nominated, the system validates their coverage on a candidate desk.
   - If no officer is named, the department's primary or round-robin routing strategy automatically designates the primary officer.

---

## 5. SLA Clock Management & Reset Protocol

Reassignment affects resolution timelines depending on whether the service classification changes:

| Reassignment Scenario                         | SLA Due Date Impact             | SLA Elapsed Clock | Escalation Status             |
| :-------------------------------------------- | :------------------------------ | :---------------- | :---------------------------- |
| **Intra-Department Handoff** (Same Category)  | Preserved                       | Preserved         | Preserved                     |
| **Cross-Department Transfer** (Same Category) | Preserved                       | Preserved         | Preserved                     |
| **Category Reclassification** (Any Transfer)  | **Recalculated from Scratch**   | **Reset to Zero** | **Cleared (`escalated = 0`)** |
| **Handover to Another Level** (Same Category) | New window of that level's days | Reset to Zero     | Preserved                     |

A level's days are the category's SLA rules naming that `role_level` (the Routing Matrix's SLA L1 and
SLA L2, in working days). A level with no rule of its own keeps the case's window; see
`sla.start_level_window`.

```mermaid
sequenceDiagram
    participant User as Actor / Approver
    participant Engine as Governance Engine
    participant Case as Grievance Case
    participant SLA as SLA Clock Subsystem

    User->>Engine: Approve Reassignment
    Engine->>Case: Apply Department & Officer
    alt Category Changed
        Engine->>SLA: Trigger Clock Reset
        SLA->>SLA: Reset Start Time to Current Timestamp
        SLA->>SLA: Clear Prior Hold Times & Reminders
        SLA->>SLA: Reset Escalation Flag to Normal
        SLA->>SLA: Calculate New Working Due Date
        SLA-->>Case: Update Due Date & Armed Escalation
    else Same Category
        Engine->>Case: Retain Existing SLA Timeline
    end
    Engine->>Case: Commit Updates & Notify
```

- **Rationale:** A transfer caused by misclassification assigns responsibility for a different type of service. The new department and assignee are held accountable to a fresh working SLA schedule rather than inheriting a depleted or breached clock caused by another department's delay.

---

## 6. Request Lifecycle & Concurrency Protection

All reassignments follow a strict state machine with active concurrency protection:

```mermaid
stateDiagram-v2
    [*] --> Evaluating

    Evaluating --> Approved : Direct Approval (Admin / Source Flag OFF / Dept Head)
    Evaluating --> Pending : Staged for Approval (Target Dept Head Queue)

    state Pending {
        [*] --> AwaitingDecision
        AwaitingDecision --> Approved : Target Head Approves
        AwaitingDecision --> Rejected : Target Head Rejects
        AwaitingDecision --> Stale : Underlying Case Mutated
    }

    Approved --> Applied : Atomic Field Save & SLA Realignment
    Rejected --> Closed : Recorded on Timeline (Case Unchanged)
    Stale --> Cancelled : Approval Blocked (Fresh Request Required)

    Applied --> [*]
    Closed --> [*]
    Cancelled --> [*]
```

### Staleness & Optimistic Concurrency Protocol

- When a change request is created, it captures an immutable snapshot of all target fields in their current state (`old_value`).
- During approval review, the system verifies that the current state of the grievance matches the snapshotted values.
- If another officer, administrator, or workflow action altered the assignment, category, or status in the interim, the request is flagged as **stale**. The approval is safely rejected to prevent overwriting intermediate decisions.

---

## 7. Security, Auditing & Notification Architecture

1. **Dedicated Entry Points:**

   - Generic, unvalidated multi-field modification endpoints are disallowed.
   - Case changes must originate from dedicated domain endpoints (`reassign`, `defer-sla`, `anonymity`) or controlled internal desk forms.

2. **Immutable Audit Trail:**

   - Every change request writes to the chronological case timeline upon creation, approval, or rejection.
   - Cryptographic status histories and audit logs capture who made the request, the approving authority, operational reasons, and before-and-after state diffs.

3. **Multi-Channel Notification Dispatch:**
   - **On Staging (`Pending`):** Notification dispatched to the designated approving department head.
   - **On Completion (`Applied`):** Real-time assignment notifications dispatched to the incoming officer and the receiving department dispatch queue.
