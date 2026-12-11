# Intention — Manager Application × Session Manager Integration

```
author:   owner (pasted into the planning session 2026-12-10)
status:   RATIFIED — by the owner, 2026-12-11, together with decision log D1–D18. The text
          below is verbatim; nothing in it was edited by the planner. A later material change
          re-opens the gate.
decisions: D1–D18, taken by the owner in the planning sessions of 2026-12-10 and 2026-12-11,
          are logged at the bottom of this file. They narrow the text; they do not rewrite it.
companions: ../research/current_architecture_assessment.md (deliverable A)
            ../master_plan.md (deliverables B, D, E, F)
            ../../../../../handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md (deliverable C; v1 in archived/)
```

---

Implementation Intention

Manager Application × Session Manager Integration

1. Objective

We intend to establish a direct integration between Manager Application and Session Manager, redistributing responsibilities between the two applications and decoupling the photography workflow from the requirement of having a previously created Shopify product.

At this stage, the objective is to research the existing Manager Application architecture and produce a detailed implementation plan and integration contract that Session Manager can subsequently implement against.

Do not begin implementation yet. First investigate the existing capabilities, identify what can be reused, identify architectural conflicts, and establish the communication contract between the applications.

2. Current Architecture

Currently, Manager Application is responsible for creating products in Shopify before Session Manager can discover them and initiate photography sessions.

During this process, Manager Application provides an interface for entering several product properties, including:

* Item type and category.
* Dimensions.
* Extension type.
* Extension quantity.
* Other item-type-specific properties.

Session Manager subsequently searches Shopify using the item's SKU, retrieves the product and its properties, and uses that information to establish the photography session and select the appropriate shooting template.

This architecture creates an unnecessary dependency on Shopify and distributes product preparation responsibilities across applications that should have different domains of responsibility.

3. Target Distribution of Responsibilities

3.1 Manager Application

Manager Application should remain responsible for:

* Restoration workflows.
* Working sections.
* Worker assignments.
* Task lifecycle management.
* Worker time tracking.
* Activity time tracking outside regular tasks.
* Photography section task management.
* Temporarily supplying basic item identification information to Session Manager.

Manager Application should no longer be responsible for preparing and creating commercial products as a prerequisite for photography.

3.2 Session Manager

Session Manager will become responsible for:

* Discovering and selecting items from supported suppliers.
* Creating photography sessions.
* Collecting item-specific properties.
* Collecting dimensions.
* Selecting appropriate shooting templates.
* Managing photography.
* Producing customer-facing condition reports.
* Conducting initial product research for pricing.
* Creating product titles and descriptions.
* Preparing and publishing commercial products.
* Communicating photographer activity to Manager Application.

Session Manager will determine when photographer activity begins, pauses, resumes or is completed, but Manager Application will remain responsible for recording and managing that activity.

3.3 Central Domain

Central Domain will eventually become the authoritative supplier of item information.

Session Manager should ultimately retrieve item identities and properties from Central Domain rather than Manager Application.

The item discovery functionality introduced through this integration must therefore be understood as a transitional solution.

However, Manager Application's responsibility for worker time management, task management and photography section management is expected to remain even after Central Domain becomes the item supplier.

These two integration responsibilities should remain conceptually separate:

1. Temporary item discovery.
2. Persistent worker and task management.

4. Session Manager Item Discovery

Manager Application must expose a dedicated integration interface that allows Session Manager to search for items using:

* SKU.
* Article number.

The minimum information required by Session Manager is:

| Property | Requirement |
|---|---|
| SKU | Item identification |
| Article number | Alternative item identification |
| Item type | Initial classification and shooting workflow |
| Upholstery | Applicable to seating furniture |
| Preview image | Visual identification during item selection |

Investigate whether additional stable identifiers are necessary for reliable communication between the applications, particularly for subsequent task and time-management operations.

The preview image is exclusively intended to help the photographer identify the physical item during selection.

Session Manager will not persist this image as part of its photography session assets because it will generate its own photographs.

The integration should not require Manager Application to provide the commercial properties necessary for selecting the final shooting template, such as dimensions, extension types or extension quantities.

Collecting these properties will become Session Manager's responsibility.

Investigate the existing data models and determine:

* Where the required information currently resides.
* How SKU and article number searches can be implemented.
* Whether searches can return multiple results.
* How item identity can be maintained consistently.
* How upholstery information is represented.
* How preview images can be supplied.
* How item types are represented and whether normalization is required.
* Whether category information is necessary in addition to item type.

The final search response contract must be documented for the Session Manager implementation agent.

5. Context About Session Manager's Workflow

This section provides architectural context. Its implementation does not belong to Manager Application.

Session Manager will support multiple item suppliers:

* Shopify, preserving the existing workflow.
* Manager Application, through this new integration.
* Central Domain, in the future.

When an item is selected from Manager Application, many commercial properties currently retrieved from Shopify will not yet exist.

Session Manager will therefore collect the required properties through a redesigned session creation interface before establishing the appropriate shooting template.

Some properties will require specialized interactive workflows.

For example, dimensions will be collected through a dedicated wireless measuring tape integration that guides the photographer through the required measurements using illustrations and step-by-step measurement capture.

That measurement integration is being developed independently.

Nothing introduced by this Manager Application integration should interfere with that parallel implementation or require changes to its architecture.

From the point at which the photography session is established and its shooting template is determined, the existing Session Manager workflow should remain substantially unchanged.

6. Photographer Time Management Integration

Manager Application already contains a Photography working section and supports recording worker time both against tasks and against activities unrelated to tasks.

Session Manager must be able to utilize those existing capabilities without independently implementing Manager Application's task management or time-accounting logic.

The integration must support the following conceptual operations:

* Start photographer activity.
* Pause photographer activity.
* Resume photographer activity.
* Complete a photography task when appropriate.

Investigate whether these operations are best exposed through individual endpoints or a unified activity-management interface.

Session Manager should communicate the photographer's actions and relevant item context. Manager Application should determine how those actions affect its internal tasks, assignments, time records and working sections.

7. Business Rules

7.1 Unpublished Item With an Existing Photography Task

When a photographer opens a Session Manager session associated with an unpublished item that has a photography task:

* Time tracking begins against the corresponding photography task.
* Leaving the active session pauses time tracking.
* Returning to the session resumes time tracking.
* Switching to another session pauses the previous item's activity and starts or resumes activity for the newly selected item.

The task remains associated with the Photography working section.

7.2 Already Published Item

When the photographer works on an item that has already been published:

* Photographer time must still be recorded.
* Time must be recorded using Manager Application's existing capability for worker activities outside regular tasks.
* An already completed photography task should not ordinarily be reopened merely because an existing published item is being photographed again.

Republishing an item must continue to be treated as activity on an already published item.

It must not be interpreted as a first publication or trigger a new photography task completion.

7.3 First Publication

When an unpublished item is successfully published for the first time through Session Manager:

* The associated photography task must be marked as completed.
* The active task-related time record must be finalized.
* Manager Application must apply its existing task completion and working section rules.
* Any resulting changes to the overall item or task lifecycle must remain Manager Application's responsibility.

Subsequent activity on the item should follow the rules for already published items.

A failed publication attempt must not complete the photography task.

7.4 Pause Reasons

Manager Application currently requires a reason when pausing a task.

Session Manager should not reproduce the existing pause-reason selection interface.

For this integration, the photographer leaving one session to work on another item should use a single standardized pause reason representing a change of active item.

Manager Application should handle the translation of this integration action into its internal pause-reason model.

Investigate whether an appropriate pause reason already exists or whether a dedicated integration-specific reason must be introduced.

7.5 Items Already Marked as Ready

Manager Application can contain items marked as ready because all their required working sections have been completed.

An unpublished item in this state must still be eligible for photography activity.

If photography work is initiated on such an item, Manager Application must handle the necessary internal reassignment to the Photography working section so that:

* Photography activity can be recorded correctly.
* The necessary task lifecycle transitions occur.
* Time is recorded using the appropriate existing task mechanisms.
* The item can subsequently return to its ready state following the applicable completion rules.

Session Manager should not need to understand or directly manipulate the underlying reassignment mechanism.

Investigate how this can be achieved using the current Manager Application task lifecycle.

8. Expected Session Activity Lifecycle

The expected interaction can be represented conceptually as follows:

```
Photographer opens Session A
    → Manager starts or resumes activity for Item A
Photographer leaves Session A
    → Manager pauses activity for Item A
Photographer opens Session B
    → Manager starts or resumes activity for Item B
Photographer returns to Session A
    → Manager pauses activity for Item B
    → Manager resumes activity for Item A
Photographer successfully publishes Item A
    → Manager determines whether this is its first publication
    → If applicable, completes the Photography task
Photographer subsequently works on published Item A
    → Manager records non-task worker activity
```

This represents the intended business behavior, not a prescribed endpoint design.

Investigate the most reliable way to implement these transitions using the existing Manager Application architecture.

9. Integration Architecture Requirements

9.1 Separation of Responsibilities

Session Manager must not need to understand Manager Application's internal:

* Task lifecycle implementation.
* Working section assignment logic.
* Reassignment procedures.
* Pause-reason identifiers.
* Time record database structures.
* Internal task state transitions.

The integration interface should express operations in terms relevant to the photographer's workflow.

Manager Application should translate these operations into its existing domain logic.

9.2 Reuse Existing Capabilities

Before introducing new models, services or time-management mechanisms, investigate the existing implementation.

Prefer extending or exposing existing domain capabilities rather than creating a parallel time-management system specifically for Session Manager.

Time records generated through Session Manager should remain compatible with Manager Application's existing reporting, analytics and worker management capabilities.

9.3 Independence From the Item Supplier

The time-management integration must not depend on Session Manager having discovered an item through Manager Application.

Session Manager must eventually be able to:

1. Discover an item through Central Domain.
2. Establish its photography session.
3. Communicate photographer activity to Manager Application.

The same principle should apply when an item is discovered through Shopify, provided its identity can be resolved correctly.

Avoid tightly coupling temporary item discovery endpoints to persistent activity-management endpoints.

9.4 Publication State

Investigate how Manager Application can reliably distinguish between:

* Items that have never been published.
* Items being published for the first time.
* Previously published items.
* Previously published items being republished.

Determine which application or service should supply this information and how Manager Application should validate and use it.

Avoid introducing unnecessary direct dependencies on Shopify.

9.5 Integration Reliability

Investigate and propose solutions for:

* Duplicate start, pause or completion requests.
* Network interruptions.
* Request retries.
* Session Manager closing unexpectedly.
* Session Manager crashing while activity is being recorded.
* Concurrent sessions.
* Switching between items.
* Switching between task-related and non-task activity.
* Preventing overlapping time records for the same photographer.
* Recovering the authoritative activity state.
* Failed publication attempts.
* Repeated publication notifications.
* Concurrent changes made directly through Manager Application.

The objective is to ensure that the recorded time remains accurate and that task transitions remain consistent even when communication between the applications is interrupted.

9.6 Authentication and Worker Identity

Investigate the existing authentication and authorization mechanisms and determine how Session Manager should communicate with Manager Application.

Establish:

* How Session Manager authenticates itself.
* How the photographer is identified.
* How photographer identity maps to an existing Manager Application worker.
* How authorization is restricted to the required integration capabilities.
* How the system prevents activity from being incorrectly assigned to another worker.

10. Transitional Architecture and Migration

The existing Manager Application product creation workflow should not be removed prematurely.

Investigate how the new integration can coexist with the current production workflow while Session Manager is being adapted.

The migration should allow:

* Existing Shopify-based photography workflows to continue operating.
* Manager Application item discovery to be introduced independently.
* Photographer time-management functionality to be tested independently.
* Commercial product creation responsibilities to move to Session Manager safely.
* Temporary Manager Application item discovery to be replaced by Central Domain in the future.
* Existing worker records, tasks and historical time records to remain intact.

Identify which existing Manager Application functionality will eventually become obsolete, but do not remove it during the research and planning phase.

11. Scenarios Requiring Explicit Resolution

The implementation plan must explicitly determine the intended behavior for the following scenarios rather than silently making assumptions:

1. An unpublished item exists but has no Photography task.
2. An unpublished item is marked as ready.
3. A published item still has an incomplete Photography task.
4. An item has multiple historical Photography assignments.
5. The photographer opens a session while another activity is already running.
6. The photographer closes Session Manager without pausing activity.
7. Session Manager loses its network connection.
8. The same photographer uses multiple Session Manager instances.
9. An item is published successfully, but the completion request to Manager Application fails.
10. A previously published item is unpublished and subsequently published again.
11. An item is discovered through Shopify or Central Domain rather than Manager Application.
12. An item cannot be matched to an existing Manager Application record.

For each scenario, explain the existing behavior where applicable, the proposed behavior and whether a product or architectural decision is required.

12. Expected Deliverables

The result of this research and planning phase should include the following.

A. Current Architecture Assessment

Identify the existing:

* Relevant domain models.
* API endpoints.
* Services.
* Task lifecycle mechanisms.
* Photography section configuration.
* Worker time-tracking mechanisms.
* Non-task activity mechanisms.
* Reassignment capabilities.
* Pause-reason mechanisms.
* Authentication and authorization mechanisms.
* Product creation and publication dependencies.

Reference relevant files, classes and functions within the repository.

B. Proposed Architecture

Describe:

* Which existing capabilities will be reused.
* Which capabilities require extension.
* Which new components are necessary.
* How integration-specific logic will be isolated.
* How temporary item discovery will remain independent of persistent activity management.
* How the architecture will accommodate the future Central Domain integration.

C. Integration Contract

Produce a standalone technical contract that can be provided directly to the Session Manager implementation agent.

For each proposed endpoint or operation, document:

* Purpose.
* HTTP method and path, where applicable.
* Authentication requirements.
* Request schema.
* Response schema.
* Required and optional properties.
* Property types and allowed values.
* Error responses.
* Idempotency behavior.
* Preconditions.
* Resulting state transitions.
* Example requests and responses.

The contract must cover both item discovery and photographer activity management.

D. Lifecycle and State Transition Documentation

Provide state diagrams or equivalent transition documentation covering:

* Starting photography activity.
* Pausing activity.
* Resuming activity.
* Switching items.
* Reassigning ready items.
* Completing photography tasks.
* First publication.
* Activity on previously published items.
* Recovering from interrupted communication.

E. Implementation Plan

Provide an ordered implementation plan containing:

* Implementation stages.
* Dependencies between stages.
* Required database changes, if any.
* Backward compatibility considerations.
* Testing strategy.
* Integration testing requirements.
* Migration strategy.
* Deployment strategy.
* Rollback considerations.

F. Open Decisions

Identify unresolved business rules and architectural decisions that require my approval before implementation.

Distinguish between:

* Decisions already established in this intention.
* Decisions that can be resolved from the existing codebase.
* Decisions requiring my input.
* Recommendations for improving the proposed architecture.

13. Implementation Boundary

You are responsible for researching and planning the Manager Application side of this integration.

Do not implement Session Manager functionality.

Do not modify the wireless measuring tape integration.

Do not implement Central Domain functionality as part of this initiative.

Do not begin modifying the Manager Application codebase until the research, proposed architecture and integration contract have been reviewed.

The resulting integration contract will be passed to a separate implementation agent working within the Session Manager repository.

The two applications must be capable of being developed independently against that agreed contract.

---

## Owner decision log (planning session, 2026-12-10)

The owner answered these during research. Each one narrows a question the text above left open.

| # | Question | Owner's answer (quoted or faithfully paraphrased) | Narrows |
|---|---|---|---|
| D1 | How is non-task time on a published item recorded? | Use the existing **personal pause reason** (declared state). "Pause reasons are rows on tables, meaning they can change; **Session Manager will configure which pause reason it should choose**, so the system stays flexible and isn't tied to data that can change." | §7.2, §9.2 |
| D2 | What decides that publication completes the Photography step? | "**The manager app doesn't need to know an item is published.** It only understands whether the task is completed or not for the photographer." | §7.3, §9.4 |
| D3 | How is the photographer identified? | By the **Manager user `client_id`**. Manager lists the eligible workers so Session Manager can map its users once. | §9.6 |
| D4 | Which API key? | **A dedicated key for Session Manager**, sent in the same `X-API-KEY` header as the other internal apps. | §9.6 |
| D5 | Who decides between task and non-task work? | **Session Manager declares it** on every activity call: `photography_task` (unpublished) or `non_task` plus its configured pause reason (published). | §7.1, §7.2, §9.4 |
| D6 | What if `photography_task` is requested for an item with no usable task? | **Refuse (409).** Session Manager falls back to `non_task`. Manager never creates tasks for the integration. | §11 scenario 1 |
| D7 | What about a crash or lost network? | Session Manager sends a **heartbeat every 60 s**. Manager pauses activity after **3 minutes** without one, backdated to the last heartbeat. | §9.5, §11 scenarios 6–7 |

### Second round (same session, 2026-12-10)

| # | Question | Owner's answer | Narrows |
|---|---|---|---|
| D8 | `non_task` when the photographer is not clocked in | Clock in **through the already established action**. Principle: *"the external API is just the front layer that allows the Session Manager to communicate with the already established actions of the Manager app."* | §6, §9.1, §9.2 |
| D9 | A published item that still has an open Photography step (§11 scenario 3) | `non_task`; the step is left alone. *"For those cases the photographer still has the worker app to use."* | §7.2, §11.3 |
| D10 | Labels and icons for the integration's system pause reasons | The planner defines the labels; the owner uploads the icons later. | §7.4 |
| D11 | Add a Photography step to an unfinished task that has none, READY or not | Yes. *"That plays the role workers have for reassigning tasks."* | §7.5, §11.1 |
| D12 | Usual acknowledgments and notifications when the integration adds that step | Yes, keep the existing behaviour. | §7.5 |
| D13 | Which env variable names the workspace for Session Manager's key | (a) A new `SESSION_MANAGER_WORKSPACE_ID`, set to the same value as Scanner's today. | §9.6 |

### Third round (2026-12-11, after the per-action scenario walkthrough)

| # | Question | Owner answer | Intention § |
|---|---|---|---|
| D14 | How does the transitional item search match? | **Prefix, case-insensitive: `ILIKE 'value%'`**, so the photographer gets partial matches without typing the whole SKU or article number. Changes contract v1 §5.1, so it ships as contract v2. | §8 |
| D15 | May the integration implement its own task, step, time or pause logic? | **No.** The endpoints are wrappers that organise data for the services Manager already uses, so a future change in behaviour happens in one central place. Where a service cannot be called as it stands (it opens its own transaction or dispatches before commit), its body moves into an in-session function that **both** the existing endpoint and the integration call. A copy is never acceptable. | §6, §9.1, §9.2 |
| D16 | A Photography step added to a task that is still in restoration (D11), why | To make sure an item that exists in Manager can record the photographer's time for **item cost calculations**. | §7.5, §11.1 |
| D17 | When does Session Manager send `complete`? (refines D2) | **On every successful publication.** *"The publication action is Session Manager's way of saying: is there a task running? Yes → the photographer has completed it."* Manager decides whether anything is open; `already_completed` and `NO_PHOTOGRAPHY_TASK` are final answers. Completing a step another photographer is on: *"no issue"*. A published item's open step (D9) is now completed by the next publication. | §7.3, §11.3, §11.10 |
| D18 | A Photography step completed without real recorded time (shot as `non_task` or untracked) | Session Manager **marks the step's time inaccurate**, through Manager's existing mark-time-inaccurate action, so it stays out of typical times and item costs use the typical instead. A flag on `complete` plus a standalone endpoint for later corrections. | §7.3, §9.2 |
| — | Confirmations | D1 lets Session Manager choose its own pause reasons per its own logic. Published-item time counted as pause on the shift: accepted. Auto-pausing work started in Manager and taking a step over from another photographer: accepted. Offline time capped at the last heartbeat: accepted. Open Photography steps on published items are handled in Manager's worker app. | — |
