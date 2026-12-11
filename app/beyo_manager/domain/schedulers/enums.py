import enum


class DelayedSchedulerTypeEnum(enum.Enum):
    NOTIFY_TO_CUSTOMER  = "notify_to_customer"
    SEND_REPORT         = "send_report"
    REMINDER            = "reminder"
    BATCH_NOTIFICATION  = "batch_notification"
    # Retired 2026-12-11 with the undo-after-complete feature: nothing creates or runs it.
    # Kept because the Postgres enum type still carries the label (production holds no rows).
    PENDING_STEP_COMPLETION = "pending_step_completion"
    STOCK_REPORT_VERSION_ACTIVATION = "stock_report_version_activation"


class RecurringSchedulerTypeEnum(enum.Enum):
    SEND_REPORT = "send_report"
    REMINDER    = "reminder"
    PIN_TASK    = "pin_task"
    AUTO_CLOCK_OUT_OPEN_SHIFTS = "auto_clock_out_open_shifts"
    PHOTOGRAPHY_ACTIVITY_SWEEP = "photography_activity_sweep"
    EXECUTION_TASK_RETENTION = "execution_task_retention"


class RecurringSchedulerIntervalValueEnum(enum.Enum):
    SECONDS = "seconds"
    MINUTES = "minutes"
    DAYS    = "days"
    MONTHS  = "months"


class SchedulerStateEnum(enum.Enum):
    ACTIVE   = "active"
    FIRED    = "fired"     # delayed only — fired once, now terminal
    PAUSED   = "paused"    # recurring only — temporarily suspended
    CANCELED = "canceled"
    ERROR    = "error"


class SchedulerOriginSourceEnum(enum.Enum):
    COMMAND = "command"  # created directly by an HTTP request command
    WORKER  = "worker"   # created by a background worker handling a task
