"""Read-only, channel-scoped access to an already published measurement view."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from .measurement_contract import MeasurementChannel
    from .measurement_month import MonthlyView
    from .measurement_pipeline import PipelineIssue, PipelineView, WindowProgress


class ProjectionStatus(StrEnum):
    AVAILABLE = "available"
    NO_VIEW = "no_view"
    UNKNOWN_CHANNEL = "unknown_channel"


@dataclass(frozen=True, slots=True)
class MeasurementProjection:
    """Selected monthly results and session-wide diagnostics, as published.

    AVAILABLE indicates that a channel view exists. Its monthly coverage,
    known and writer-confirmed peaks, and forecast carry their own evidence.
    Writer confirmation in this view does not establish durable storage.
    """

    channel: "MeasurementChannel"
    status: ProjectionStatus
    monthly: "MonthlyView | None" = None
    session: UUID | None = None
    started_at: datetime | None = None
    as_of: datetime | None = None
    windows: "tuple[WindowProgress, ...]" = ()
    issues: "tuple[PipelineIssue, ...]" = ()
    loss_span: tuple[datetime, datetime] | None = None
    issue_overflow: int = 0


def project_measurement(
    view: "PipelineView | None", channel: "MeasurementChannel",
) -> MeasurementProjection:
    """Select by full channel identity without recalculating the snapshot."""
    if view is None:
        return MeasurementProjection(channel, ProjectionStatus.NO_VIEW)

    monthly = next((month for month in view.months if month.channel == channel), None)
    return MeasurementProjection(
        channel=channel,
        status=ProjectionStatus.AVAILABLE if monthly is not None else ProjectionStatus.UNKNOWN_CHANNEL,
        monthly=monthly,
        session=view.session,
        started_at=view.started_at,
        as_of=view.as_of,
        windows=view.windows,
        issues=view.issues,
        loss_span=view.loss_span,
        issue_overflow=view.issue_overflow,
    )
